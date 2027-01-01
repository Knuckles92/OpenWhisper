# Changelog

All notable changes to OpenWhisper will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Releases use `major.minor.patch` numbering. Normal routine releases use a zero-padded two-digit patch after each `major.minor.0` milestone (`X.Y.01`, `X.Y.02`, …, `X.Y.99`; continuing from `2.9.2` as `2.9.03`, `2.9.04`, and so on), with minor and major bumps reserved for deliberate milestones. Updates compare version segments numerically, so `2.9.03` follows `2.9.2` and `2.9.10` follows `2.9.09` (just as `2.8.91` followed `2.8.9` and the 2.6 line used `2.6.01` to `2.6.15`).

## [Unreleased]

### Added

- **Stop and copy from the recording overlay.** The red square stops recording and starts transcription. When live text appears, Copy saves it to the clipboard without stopping. After a dictation finishes, a green Copy button offers the final text for three seconds. Stop and live Copy are available where overlay clicks keep the destination focused.
- **Walkthrough overlay controls** now stack Capture step, Pause or Resume, and Finish on the right, leaving the top row free for the badge and language.

### Changed

- **The overlay's × now works while you record.** It appears as soon as recording starts, not only once it stops. One click throws the recording away: nothing is transcribed or pasted, and releasing a push-and-hold key afterwards does nothing. Walkthroughs still have no ×. ([#250](https://github.com/Knuckles92/OpenWhisper/issues/250))

## [2.9.27] - 2026-12-31

### Added

- **Paste into the original window (Windows).** Turn on **Settings → App → General → Output → Paste into original window** and a dictation goes to the window you were in when you started recording, even if you switch apps before it is transcribed. The overlay names the window. Keep the intended tab and field selected. If the window is unavailable or the browser title changes, the transcript stays in History. This option is off by default.

### Fixed

- **USB microphones plugged in after startup or exposed only on WASAPI/DirectSound now appear in microphone pickers.** Opening the Quick Record microphone menu, **Settings → Recording**, or reopening Settings automatically re-reads PortAudio when nothing is recording or playing. On Windows, inputs available under WASAPI or DirectSound that are missing from MME (or collide on MME's 31-character name limit) are now listed alongside MME devices instead of being hidden.
- **Whitespace-only text filters no longer strip timings from later filters and plugins.** A **Before AI cleanup** filter that only adds paragraph breaks or other whitespace (such as `examples/hooks/pause-paragraphs.ps1`) now keeps `segments` and `words` intact for subsequent filters and plugins. `examples/plugins/drop_invented_endings.py` (v1.0.1) also preserves existing paragraph breaks when trimming an invented ending.

## [2.9.26] - 2026-12-30

### Added

- **Cancel a dictation from the overlay.** An **×** appears at the right end of the overlay as soon as recording stops and stays through transcription and AI cleanup. One click discards the dictation and pastes nothing. Hover over it to see your Cancel shortcut.
- **Text filters can ask for word timings.** Turn on **Send word timings** on a **Before AI cleanup** filter and local Whisper adds a `words` list with each word's start and end, so a filter can find pauses inside one long segment. It is off by default, applies to full local Whisper decodes only, and can add to transcription time. `examples/hooks/pause-paragraphs.ps1` starts a new paragraph after a pause of 700 ms or more.
- **Text filters can see how sure Whisper was.** With local Whisper, each timed segment sent to a **Before AI cleanup** filter or plugin now includes its confidence, silence, repetition and retry scores. Transcripts don't change.
- **An example plugin drops invented endings.** [Drop invented endings](docs/plugins.md#try-dropping-invented-endings) removes text Whisper made up after your last words, such as a "Thank you." nobody said. It is off unless you add it, and it can be wrong.
- **See local Whisper move through a recording.** While it transcribes, a thin bar on the recording overlay, and the bar on an uploaded file's card, fill as each segment is decoded, with the percentage beside "Transcribing"; it stops at 96% until the text is ready, since Whisper can work on past the last words. It is approximate and moves in steps; a recording under about 30 seconds often finishes in one step. Other engines keep the untimed animation. "Processing" shows the same while it removes speaker echo, which is what takes longer for a longer recording. Turn both off under **Settings → Appearance → Transcription progress**.

### Changed

- **Choose which computer does each job in one place.** **Settings → Dictation → Remote engine** now lists dictation, meetings, AI cleanup, meeting AI and records, each with a switch between this computer and the paired host, and shows the engine or provider doing it now. **Send all** moves everything the host offers. This replaces **Use for dictation**, **Use for meetings** and the separate capability switches.
- **Moving a job back restores what you had.** Dictation returns to the engine it used before the host, and an AI feature to its own provider. A feature that was off goes back to off.
- **Sharing this computer takes one screen.** Paired computers come first. **Add a computer** holds the pairing code, invite link and QR code. What paired computers may use sits together in one card, and the port, Tailscale pairing and installer settings fold into **Connection**. Rename and Remove moved to each computer's **⋯** menu.
- **Letting paired computers manage MCP asks first**, because its access token can read every dictation and meeting saved on the host.

## [2.9.25] - 2026-12-26

### Added

- **View host-wide stats from any paired computer.** Open **Stats → Connected host** to see requests, words, decode speed, and activity across all clients. Choose Week, Month, or All time. Update both the host and client to use this view.
- **Choose whether to share device names.** Paired computers see names by default. To show numbered labels instead, turn on **Hide device names in shared stats** under **Settings → Models & storage → Host Mode** on the host.

### Changed

- **The Host tab is now Hosting.** It shows work this computer handles for paired devices. **This computer** still shows personal usage.
- **Copy reviewed logs to the clipboard.** The Export menu makes the copy option easier to find, and the button confirms when the text has been copied.

## [2.9.24] - 2026-12-23

### Changed

- **Choose Plain dictation or an AI cleanup profile on Quick Record.** Select a tile, then click **Start Recording**. The checkmark and the line below Start show what the next recording will use. Right-click a profile to record with it just once.
- **Change the microphone and dictation language on Quick Record.** A smaller audio drop area leaves room for the current model, remote connection, latency and hardware details when the host reports them.

## [2.9.23] - 2026-12-23

### Fixed

- **Recording again with the shortcut no longer crashes the app.** In 2.9.21 and 2.9.22, the first recording worked and the next one started with a keyboard shortcut could close OpenWhisper.
- **Canceling Retry all in History can no longer crash the app.** It updated the window in the same unsafe way.

## [2.9.22] - 2026-12-23

### Added

- **Check a log before you share it.** Exporting logs now shows the private details it recognizes: your user name, file names, computer names, microphones and speakers, email and network addresses, and keys. They are replaced in the copy unless you choose to show them, and you can add words of your own. The logs on your computer don't change. The check can miss things, so read through the file before you send it.

### Changed

- **An unexpected error no longer closes the app.** When a button or menu item hits an error, OpenWhisper now logs it, says so on the status line and keeps running, so a recording or meeting in progress carries on. Details are in **Help → View Logs…**.
- **The Logs window has a new layout.** **Help → View Logs…** lists each day down the left with its warnings and errors. Hold Shift or Ctrl to pick several days, or choose **All days**; this replaces the date buttons and the custom range. Entries are rows with the time, the part of the app and the message, and an error's details sit under it. **Export…** lets you choose what is on screen, only the warnings and errors, or everything kept.

### Fixed

- **Help → About no longer crashes the app.** It opens again and shows your version, install type and record shortcut.
- **Importing existing speech models no longer crashes.** This fixes **Import…** in Guided setup and **Add custom models…** on the Meeting Mode voice page.
- **Open in reader no longer crashes from a History entry.** It opens the reading window, titled with the recording's file name or time.
- **A paired computer now always says when its host switched engines.** It could say the host stopped answering instead, if it checked just as the connection was closing.

## [2.9.21] - 2026-12-22

### Added

- **Record with a cleanup profile in one click.** Quick Record now shows a tile for each profile. Click one to record with it, or drop an audio file on it to transcribe the file in that format.
- **Standard cleanup is a tile.** The everyday AI cleanup now sits first among the profile tiles, in place of the **AI cleanup** switch on Quick Record. Click it to record with it. Right-click it to have **Start Recording** and the standard shortcut use it, or to open its settings. If AI cleanup was on, it is already the default; with no default you get your plain words, now called plain dictation.
- **Try another style.** After a dictation, have the same words written again with another profile. The new version stays in the window for you to copy; it isn't pasted or saved over the original in History.
- **Recent recordings on Quick Record.** Your newest recordings are listed under the tiles, ready to copy or open.
- **Give a profile its own colour and icon.** Its tile, its recordings and the recent list on Quick Record all use them.
- **Try a profile before you save it.** **Settings → Profiles** can run sample words through a profile while you are still editing it.
- **Ideas for new profiles.** Start from a chat message, to-do list, meeting notes, status update, commit message or journal entry.

### Changed

- **The main window has a side rail.** **Quick Record**, **Walkthrough** and **Meeting Mode** now sit down the left side, with **Stats**, **Settings** and **To tray** below them, in place of the tabs and the bottom row of buttons. In a narrow window the rail shows icons only; point at one for its name.
- **The window keeps its size when you switch modes.** Quick Record, Walkthrough and Meeting Mode now share one size. If you drag the window to another size, every mode keeps that too.
- **See what's recording from any mode.** A red dot on the rail marks the mode that is recording, and a meeting shows its running time there too. The dot turns grey while a meeting is paused.
- **Quit left the main window.** Use **File → Exit**, `Ctrl+Q` or the tray menu. Compact Mode keeps its **Quit** button.
- **Host Mode keeps the rail.** Click a mode to leave Host Mode and open it.
- **Quick Record has a new layout.** Start, the speech engine and the switches for live preview and echo cancel sit on the left. On the right, one stage shows your profiles, then your voice and words as you speak, then the finished text. The window keeps its size throughout. Click **Change** beside the engine to choose a model or computer.
- **Profile choice moved from the menu to the tiles.** To have **Start Recording** and the standard shortcut use a profile, right-click its tile.
- **Settings → Profiles has a new layout.** Profiles are the same tiles you click on Quick Record, and each one opens into its own editor. Apps and sites are now chips you add and remove, and the page says when a profile can't be used automatically and why. **New profile** on Quick Record goes straight to a new one, and a tile's right-click menu opens that profile.

## [2.9.20] - 2026-12-21

### Changed

- **Stats** now has a sidebar for jumping between sections in **This computer** and **Host**. Compare paired computers’ activity, decode speed, connection status, and storage in one table. The layout adapts to narrow windows and follows your light or dark theme.

### Fixed

- **Quick Record transcription expand and collapse animations no longer jitter.** Expanding or collapsing the Transcription card now resizes the card and window smoothly in one pass without layout jumps, post-animation bounce, or scrollbar flicker.

## [2.9.19] - 2026-12-21

### Added

- **Open History entries in the reading window.** The History entry dialog now renders Markdown for uploaded files and includes **Open in reader** for search, zoom, PDF/HTML export, and Print. Long dictations in Quick Record also show the reading-window button.
- **Re-enable meeting delete confirmations in Settings.** **Settings → Meeting Mode → After the meeting → Ask before deleting a meeting** lets you restore the delete confirmation prompt after checking "Don't ask me again."
- **Quick menu access to Export History, Walkthrough Library, and What's New.** Added **File → Export History…**, **View → Walkthrough Library**, and **Help → What's New…**, plus the **Host Mode** pill button on compositor-managed (Omarchy/Wayland) headers.

### Changed

- **Refreshed Guided Setup, About, and Meeting dialogs.** Reopening **File → Guided setup…** now lets you switch between Local, Remote engine, and Host roles, adds **Import…** for existing local models, includes **Clean up** in Host setup, and recommends Parakeet MLX on Apple Silicon for multilingual dictation. Styled **Edit meeting**, **Meeting screenshots**, **Set up Meeting Mode**, **Copy meeting agent prompt**, and **Save as write-up style** to match the app theme, updated browser-first and "AI insights" switch copy, standardized **Original / AI** and **Copy Original** labels across history and transcripts, and replaced legacy `"Pi"` activity labels in the meeting web dashboard with neutral **Agent** labels.
- **Clearer Settings labels and search.** The Settings footer now notes when a page requires clicking **Save**, **Settings → Home** shows the active engine's runtime instead of only Whisper's, **Models & engines** displays both model folders and macOS-accurate device choices, and Settings search now indexes Walkthroughs, Cleanup profiles, Call detection, API & MCP, and Remote engine tiles before those pages are opened.

### Fixed

- **Changing Device or Quantization in Models & engines no longer crashes after opening Voice model.** Fixed a broken callback into the retired Runtime page, and fixed uploaded-file reading windows so they refresh typography and colors on theme or font-size changes.
- **Accurate Remote engine AI cleanup status, truthful History delete prompts, and Meeting readiness checks.** Fixed **Settings → Home** showing "API key needed" for paired Remote engine cleanup, fixed **HistoryEntryDialog** deletion to respect "Don't ask me again," offer local audio removal, and warn accurately for host-kept records, gated call-detection meeting starts through Meeting Mode readiness checks, stopped Linux setup from chaining into a second audio modal, fixed post-meeting recap note counts and live transcript-correction filtering, and gated Dictionary auto-learning to platforms that support cursor text reading.

## [2.9.18] - 2026-12-20

### Added

- **Recording sounds** play when you start, stop, or cancel dictation. They're on by default and stay silent during meetings. Turn them off in **Settings → Dictation → Recording → Recording sounds**.

### Fixed

- **Walkthroughs restore the main window when finished.** When **Minimize to tray** hides OpenWhisper at the start of a walkthrough, finishing or canceling brings the window back without stealing focus from your destination app. If the window was already in the tray or minimized, it stays there.
- **Rapid Instant walkthrough captures no longer crash.** Fixed a Qt cleanup race when snapping screenshots in quick succession.

## [2.9.17] - 2026-12-19

### Added

- **Cohere transcript style on paired computers.** In Quick Record or Upload File, choose **Remote computer → Style → Clean** to leave out filler words and repetitions. The choice applies to the host and its connected clients. Both computers need this update to change the style remotely.
- **Quick Record during meetings.** Use the recording shortcut or the Quick Record tab while Meeting Mode is running. Private keeps your mic out of the meeting recording while you dictate. Choose Shared in **Settings → Meeting Mode → Voice & speakers** to include it. Mute your call separately if others should not hear you.

### Changed

- **Cohere Transcribe 2 and Nano default to Clean.** OpenWhisper leaves out filler words and repetitions unless you choose **Verbatim**. Existing saved choices are preserved.

### Fixed

- **Cohere Transcribe, Qwen3-ASR and Fourier now retry shorter sections when a decoder hits a length limit or stops on repetition.** Native retries skip digital silence to avoid adding words during pauses. OpenWhisper accepts the transcript only when every section succeeds. In Meeting Mode, the original audio stays available for **Finalize** if recovery fails.

## [2.9.16] - 2026-12-18

### Fixed

- **Export Logs opens the save dialog again.** Clicking the button could close OpenWhisper before you chose a file.
- **Meeting Mode keeps the latest transcription warning on screen.** If transcription fails for several saved audio segments during a meeting, you can review the warning after ending the recording without dismissing a popup for each segment. Search **Help → View Logs…** for `Meeting error` to find the times and types of meeting engine failures.

### Changed

- **Quick Record takes up less space.** Removed the Command Mode setup link and shortcut reminder below the recording controls. You can still set the shortcut in **Settings → Commands**.

## [2.9.15] - 2026-12-17

### Added

- **Recover failed recordings in History.** **Needs retry** lets you retry one or all available clips, keep a recording for later or discard it. Failed clips get priority within storage limits, and a successful retry updates the original entry.

### Fixed

- **Storage limits keep the newest recordings.** When several clips are saved in the same second, OpenWhisper now removes the oldest eligible clip first, even if the files have identical modification times.
- **Deleted local references stay reserved.** New recordings, uploads and meetings no longer take an earlier entry’s number. The upgrade cannot recover references already reused by older versions.
- **Search and agents see approved transcript corrections.** Find either spelling, check the original evidence and undo edits to a term or a single occurrence.
- **Meeting action items keep their deadlines.** The desktop, dashboard, reports and agent tools now agree on dates saved as either `deadline` or `due_date`.

### Changed

- **Past Meetings opens faster for large archives.** OpenWhisper now looks up the first nonblank line of each meeting without sorting the entire transcript.
- **Large upload queues stay more responsive.** When a file starts or finishes, OpenWhisper refreshes just that row.
- **Agents can search long histories faster.** Partial words and punctuation still match literally. Building the local search indexes takes extra disk space and can slow the first launch after updating.
- **Support reports include dictation paste timing.** For successful automatic pastes, the report measures the time from Stop until OpenWhisper sends the paste shortcut, including clipboard preparation.

## [2.9.14] - 2026-12-13

### Added

- **Choose cleanup profiles by app or website.** Assign apps and sites under **Settings → Personalize → Profiles**. With AI cleanup and app awareness enabled, a site takes priority over its browser. Selecting a profile in Quick Record overrides both.
- **Insert variables in snippets.** Add dates, times, the focused app or site, and text from other saved snippets. Clipboard text requires permission for each snippet.
- **Save annotated screenshots with meetings.** Capture a region during recording and reopen it by timestamp from **Past Meetings → Read meeting**. Images follow the recording into backups and configured paired storage. Guest dashboards and AI notes exclude them.
- **Get a reminder during long meetings.** Choose an interval in **Settings → Meeting Mode → Call detection → Meeting check-in**. The reminder counts only recording time and lets you keep recording or end the meeting. It's off by default.

### Changed

- **Saved meetings now show each available action on its own row.** Use the keyboard or click anywhere on a row to open the report, copy the transcript, edit the meeting or rerun speaker identification.
- **The call-end notification shows how long you have before recording stops.** Choose **Keep recording** or close the notification to cancel the 30-second countdown. The notification disappears as soon as you stop recording.

## [2.9.13] - 2026-12-12

### Added

- **Transcribe dictation and files with Gemini Transcribe 1, Gemini 4 or GPT-6.3 Astra.** Choose **Cloud API** and select Google Gemini or OpenAI. Gemini Transcribe 1 uses verbatim mode. The picker marks Gemini 4 and Astra as **multimodal**. OpenWhisper sends recordings to your chosen provider after you stop recording.
- **Optional speech segment timestamps in dictation text filters.** Before-cleanup hooks can receive segment text and start/end times from a full local faster-whisper decode, allowing pause-based formatting without AI cleanup. Timings are omitted when unavailable or after the text changes.
- **Plugins (beta)** let you change dictated text or respond to events. In **Settings → Automate → Plugins (beta)**, paste a public GitHub URL or drop a Python file. Review the code before enabling it with your account's permissions. Check recent runs or disable all plugins to troubleshoot. The [plugin guide](docs/plugins.md) includes a [line break example](examples/plugins/separate_dictations.py) for [#199](https://github.com/Knuckles92/OpenWhisper/issues/199).

### Changed

- **Quick Record automatically retries interrupted transcriptions.** The overlay shows up to three retries. Recovered text is ready to copy, and if the retries fail you can still retry the saved recording from History.
- **The Models & engines sidebar is wider and resizable.** Drag the divider to adjust the width of both **By Model** and **By Engine**. Long names wrap beside their download counts when space is tight.
- **New website address.** OpenWhisper’s About dialog and Windows and Linux installers now link to [openwhisper.app](https://openwhisper.app/). The About dialog also links to the [user guides](https://openwhisper.app/docs/) and [GitHub repository](https://openwhisper.dev/).

### Fixed

- **Quick Record recovers after a paired computer updates the host's speech runtime.** If the selected model couldn't load because its runtime was missing or outdated, the host retries it automatically. The warning clears when the client reconnects, without switching models.
- **Paired computers can update speech engines before switching models.** The host tab in Models & engines now offers **By Model** and **By Engine** views. If Cohere Transcribe needs a newer transcribe.cpp runtime, choose **Update engine** there before **Use on host** becomes available. The host keeps its current model until you confirm the switch.
- **Fixed a crash while quitting for a Mac update.** OpenWhisper now keeps Qt alive until the outgoing process finishes its shutdown steps.

## [2.9.12] - 2026-12-11

### Fixed

- **Mac setup now checks Accessibility before promising auto-paste.** Open Accessibility settings directly from Guided setup, or use the signing notice to restore access after an update. If the microphone test fails or stays silent, you can open Microphone settings from the test.
- **Mac auto-paste repair now helps you add the right copy.** If OpenWhisper disappears from Accessibility after repair, use the new steps and **Copy App Path** to select the running app, even when several copies are installed.

## [2.9.11] - 2026-12-11

### Changed

- **OpenWhisper for Mac is now signed with Developer ID and notarized by Apple.** This update may prompt you to grant permissions again. If recording or auto-paste stops working, check **System Settings → Privacy & Security → Microphone** or **Accessibility**. If everything works, no action is needed. Future updates signed by the same developer should keep your permissions.
- **The tray Launcher puts recording and meeting controls in one place.** Start or stop dictation, finish a walkthrough, or pause and resume a meeting from the main button. End meeting stays separate and asks for confirmation. On Linux desktops that draw their own tray menus, choose **Open Launcher** to see the new layout.
- **Faster Quick Record with the Remote engine** — the microphone opens while OpenWhisper contacts the paired computer. Audio stays local until the host accepts. If it declines or times out, finish recording and retry the dictation from History.

### Fixed

- Fixed a crash that could occur when the tray Launcher refreshed after you showed or hid the main window.

## [2.9.10] - 2026-12-11

### Added

- **Per-shortcut disable and global hotkeys master toggle.** Every shortcut in **Settings → App → Hotkeys**—including previously required bindings (`Record hotkey`, `Cancel`, `Enable or disable hotkeys`, and `Minimize to tray`)—can now be cleared individually, showing `Off — click to set` and stopping its listener immediately (removing the OS keyboard hook altogether once all shortcuts are cleared). A new persistent **Enable global hotkeys** switch at the top of the Hotkeys page preserves saved bindings while tearing down OS keyboard and mouse hooks across Windows, macOS Carbon, Linux X11, Wayland/Omarchy, and Qt, suppressing watchdog and sleep-resume hook re-registration, and updating Quick Record, Settings, and tooltip hints while keeping UI and tray recording working normally. ([#198](https://github.com/Knuckles92/OpenWhisper/pull/198))
- **Upgraded transcript and meeting viewer with search, export, sections, and meeting actions.** Rebuilt the native transcript and meeting reader with dedicated header, navigation/tabs, find bar, and footer chrome, a wide-layout toggle, zoom reset, and reading stats. Added in-document search with highlights, match-case/whole-word toggles, next/previous navigation, selected-text search, and cross-tab match jumping; section-heading extraction and jump menu; selection-aware, Markdown-stripped plain-text, full-document, and meeting ref copying; export to Markdown, full meeting Markdown, plain text, HTML, and PDF plus light-ink printing regardless of active theme; and integrated meeting metadata with **Edit**, **Notes/tags**, **Open in Web**, **Show in Folder**, and keep-page **Reload** actions. ([#196](https://github.com/Knuckles92/OpenWhisper/pull/196))

### Changed

- **Read dictation caret context when recording stops.** For dictations with **Read text near the cursor** enabled, OpenWhisper now defers reading surrounding text and selection until recording stops (while audio transcribes), so cleanup context, paste joining, and dictionary learning match where the text will actually be pasted rather than where recording began. App identity is still captured at recording start for app styles and history, and Command/Action modes continue reading on-screen text at start. ([#195](https://github.com/Knuckles92/OpenWhisper/pull/195))

### Fixed

- **No unwanted spaces inserted around unspaced scripts.** Auto-inserted leading and trailing spaces when joining pasted text with surrounding cursor context are now skipped next to unspaced scripts (CJK, Japanese, Thai, Lao, Myanmar, Khmer), while preserving spaces for Korean and spaced scripts. ([#195](https://github.com/Knuckles92/OpenWhisper/pull/195))

## [2.9.09] - 2026-12-09

### Added

- **Separate local speech engines from models with an explicit Engine selector and By Model / By Engine pivot.** Local inference engines (`transcribe.cpp`, `NeMo-Speech`, `MLX`, `faster-whisper`, `PyTorch`, `Moonshine Voice`) are now first-class concepts distinct from model families and weights. Quick Record's unified Local card shows an explicit **Engine** field beside **Model**—auto-filled and locked for single-engine models, and unlocked as an engine selector when a model supports multiple engines (such as Parakeet TDT 0.6B v3 across MLX and NeMo-Speech on Apple Silicon, which now appears once in the Model dropdown instead of twice). In **Settings → Models & engines**, a pinned **By Model | By Engine** pivot lets you browse by model family or by inference engine, with engine-scoped banners, shared Device persistence across backends powered by the same engine, clickable Engine/Family filter pills on model rows, **By engine** sorting and search, and Engine metadata in the model inspector. ([#192](https://github.com/Knuckles92/OpenWhisper/pull/192))
- **Clear GGUF engine detection for custom Parakeet models.** Inspecting custom GGUF files now recognizes `transcribe.cpp` `stt.*` Parakeet models automatically and rejects incompatible `parakeet.cpp` GGUF files up front with an explanatory message instead of failing at load time. ([#192](https://github.com/Knuckles92/OpenWhisper/pull/192))

### Changed

- **Consistent Engine terminology across local speech settings.** Custom speech model format options, Voice model settings, and Downloads banners now refer to inference **Engines** (`transcribe.cpp`, `NeMo-Speech`, `MLX`, `faster-whisper`, `PyTorch`, `Moonshine Voice`) instead of mixing internal runtime labels with model names, while keeping existing settings keys, MCP tools, and remote-host contracts backwards-compatible. ([#192](https://github.com/Knuckles92/OpenWhisper/pull/192))

### Fixed

- **Host Mode's single column fits a narrow tile.** In a window narrower than about 530 px, such as a tile a quarter of the screen wide on Omarchy, the Host Mode page was cut off at the right: Stop sharing, the Constellation choice, the model picker and the links in Paired computers were out of reach. A row that doesn't fit now puts its items under each other instead, down to a 420 px tile: the look picker goes over its caption, the sharing button under the status, what a connected computer is doing under its name, and the Paired computers links one under the other, with the long one said as "Manage in Settings". A long model name wraps in the Engine card instead of widening it, and the stat tiles go one to a line in text too large for two. At 700 px and wider the page is as it was. A window opened narrow and then widened also no longer gets a look back up to 20 px before it fits, with a caption squeezed to a few letters. The classic interface shares the layout; its window doesn't go below 650 px, and there this ends the MCP card reaching 2 px past the page at one width. ([#188](https://github.com/Knuckles92/OpenWhisper/pull/188))
- **Host Mode's numbers no longer go back to zero when the app restarts.** The Transcriptions, Speed and Audio transcribed tiles on the Host Mode page, and each paired computer's count, were kept in memory, so an update or switching sharing off and on wiped them. They now count today's work from the saved host stats: they pick up where they were after a restart and start over at midnight. Recent activity is still a log of the running session.

## [2.9.08] - 2026-12-08

### Added

- **Cohere Transcribe 2 and Transcribe 2 Nano as local speech models.** Cohere's new open models (released 2026-12-07, Apache-2.0) run on the bundled transcribe.cpp runtime on Windows x64 and Linux x86_64, on the CPU or a Vulkan GPU, for dictation, uploads, meetings and Host Mode. They cover 14 languages with automatic detection, time every word for meeting segments, and return nothing for silence. Nano (528 MB) is the default and supports live preview; Transcribe 2 (2.35 GB) is the most accurate open model on the Open ASR Leaderboard at release. Other quantizations can be added as custom models. ([#186](https://github.com/Knuckles92/OpenWhisper/pull/186))
- **Verbatim or clean transcripts.** A new **Style** field for Cohere Transcribe chooses between every word as spoken and a transcript without filler words and repetitions. It applies to the local models and to Cohere's API, and changing it reloads nothing. ([#186](https://github.com/Knuckles92/OpenWhisper/pull/186))
- **Cohere as an API transcription server.** Choose **API → Cohere** to upload recordings to Cohere's Audio Transcriptions API with a `COHERE_API_KEY`, using Transcribe 2 or Transcribe 2 Nano. File types Cohere does not accept, such as M4A, are converted to WAV before upload. ([#186](https://github.com/Knuckles92/OpenWhisper/pull/186))

### Changed

- **Three looks for the Host Mode page.** View → Host Mode now opens as a **Signal flow**: paired computers on the left (who is connected, who is being transcribed for, who is away), this computer's engine in the middle, and what went back on the right, with wires that move only while audio is being decoded. Two more looks, **Bento deck** (everything in tiles) and **Constellation** (paired computers around this one, on your network or over Tailscale), are one click away in the picker at the top of the page or under **View → Host View**, and the choice is remembered. The page also shows transcriptions per quarter hour, the speed of recent requests, and how much paired computers keep on this computer. Host Mode's window opens wider to fit (1180 × 900; an older, narrower host window is widened once), and a window too narrow for the look picked keeps the single column the page had before. ([#185](https://github.com/Knuckles92/OpenWhisper/pull/185))
- **Host Mode's looks fit a half-screen tile on Omarchy.** The Signal flow, Bento deck and Constellation now show wherever the page is wide enough for them, which the page asks of the look itself at the font and text size in use instead of waiting for a fixed 960 px. On Omarchy, where a tiled window can't widen itself, all three fit a tile half of a 1920 px screen (941 px) at the usual text size; a third of that screen keeps the single column, and the look comes back by itself when the tile widens, the text gets smaller, or what made the page too wide (a connected computer's row, a pairing code) goes away. In both interfaces this also ends the Bento deck being cut off at the right in a window a little too narrow for it. To fit, a look says "Manage sharing and paired computers in Settings" as "Manage in Settings" (the full sentence is its tooltip), a narrow Connected now row keeps the computer's name and lets its address go first, and the Bento deck's rows keep their shares of the page, so Recent activity no longer wraps to a few words a line. On Omarchy the decode meter, the Constellation map and its name cards have the desktop's 2 px corners like the cards around them. Limit: in a tile narrower than about 530 px the single column was already cut off at the right before these looks, and still is. ([#187](https://github.com/Knuckles92/OpenWhisper/pull/187))
- **transcribe.cpp runtime updated from 0.4.1 to 0.6.0.** Needed for Cohere Transcribe; Parakeet Unified, Parakeet TDT-CTC 110M and Qwen3-ASR run on it as before. Installers include it. A runtime downloaded earlier shows **Update available** in **Downloads**, and choosing a Cohere model before updating asks for the update instead of failing to load. ([#186](https://github.com/Knuckles92/OpenWhisper/pull/186))
- **Live preview says when it is the model, not the engine, that can't preview.** Cohere Transcribe 2 points to Nano. ([#186](https://github.com/Knuckles92/OpenWhisper/pull/186))

### Fixed

- **A multilingual custom model on Parakeet Unified no longer fails when its language is Auto or one it lacks.** transcribe.cpp refuses "auto" and any language a model doesn't list, such as Mandarin for Parakeet v3; a model that detects languages is now asked to detect instead. ([#186](https://github.com/Knuckles92/OpenWhisper/pull/186))

## [2.9.07] - 2026-12-06

### Added

- **Inline remote engine discovery and pairing in Quick Record.** Scan your local network and Tailscale hosts directly inside Quick Record, connect with single-host or multi-host flows, review approval codes and pairing status inline, or open manual setup without leaving the tab. ([#182](https://github.com/Knuckles92/OpenWhisper/pull/182))
- **Core Audio Process Taps for macOS Meeting Mode (macOS 14.2+).** System audio capture now uses Core Audio Process Taps (`AudioHardwareCreateProcessTap`) with the lighter "System Audio Recording Only" permission instead of requiring full Screen Recording access or an app restart, falling back to ScreenCaptureKit on macOS 13–14.1. ([#183](https://github.com/Knuckles92/OpenWhisper/pull/183))
- **Accessibility focus context on macOS.** Enabled `AxTextReader` caret and selection context reading via the macOS Accessibility API once Accessibility permission is granted. ([#183](https://github.com/Knuckles92/OpenWhisper/pull/183))

### Changed

- **Native macOS UI polish.** Resolved `.AppleSystemUIFont` across stylesheets with zero missing `"Segoe UI"` warnings, switched menu/tooltip/dialog shortcut labels to native `⌘` glyphs, kept floating overlays (`WaveformOverlay`, `CallDetectionCard`, `WalkthroughReadyCard`) visible across all Spaces and full-screen apps, and updated Meeting Setup and echo-cancellation copy for System Audio Recording permission. ([#183](https://github.com/Knuckles92/OpenWhisper/pull/183))
- **Optional local Keychain code signing for macOS builds.** `scripts/build_installer_macos.sh` now supports `OPENWHISPER_MACOS_LOCAL_CODESIGN_IDENTITY` so personal macOS rebuilds preserve Accessibility and System Audio permissions. ([#183](https://github.com/Knuckles92/OpenWhisper/pull/183))

### Fixed

- **Reliable macOS auto-paste and synthetic copy.** Switched synthetic `⌘V`/`⌘C` keystrokes to a private Quartz `CGEventSource` so releasing recording hotkey modifiers never corrupts paste or copy, and fixed `HotkeyManager` singleton initialization. ([#183](https://github.com/Knuckles92/OpenWhisper/pull/183))
- **Settings dialog placement on compact MacBook displays.** Clamped `SettingsDialog` within the display's available geometry before showing so it no longer opens under or above the menu bar. ([#183](https://github.com/Knuckles92/OpenWhisper/pull/183))

## [2.9.06] - 2026-12-05

### Added

- **Configurable save folders for recordings, meetings, and captures.** Choose where OpenWhisper stores local recordings, meetings, and walkthrough captures in Settings, set a host-wide save folder in Host Mode, or override save locations per paired client—with optional file migration that updates history and meeting paths automatically. ([#180](https://github.com/Knuckles92/OpenWhisper/pull/180))
- **Host Mode storage panel, quotas, and usage statistics.** Manage paired clients' storage folders, retention, and disk quotas directly in the Host Mode settings panel, and inspect persistent host usage statistics in the new usage dashboard. ([#171](https://github.com/Knuckles92/OpenWhisper/pull/171), [#177](https://github.com/Knuckles92/OpenWhisper/pull/177))
- **Remote Meeting Mode intelligence across paired clients.** Paired clients can now read live meeting state and proxy Meeting Mode AI intelligence actions through the host with per-client capability controls and MCP coverage. ([#178](https://github.com/Knuckles92/OpenWhisper/pull/178))
- **Unified record references (`R-001`, `U-001`, `M-001`, `W-001`) and History pill UI.** Recordings, uploads, meetings, and walkthroughs now share consistent monotonic references across the History list, pills, and exported JSON. ([#168](https://github.com/Knuckles92/OpenWhisper/pull/168))

### Changed

- **File uploads are now part of the Quick Record tab.** Drop or choose audio files directly inside Quick Record with an inline file results card instead of switching to a separate Upload File tab.
- **Polished Host Mode and remote capability settings.** Framed capability rows, status badges, capability chips, and clearer meeting note-taker and browser-sharing labels across light and dark themes. ([#172](https://github.com/Knuckles92/OpenWhisper/pull/172), [#173](https://github.com/Knuckles92/OpenWhisper/pull/173), [#175](https://github.com/Knuckles92/OpenWhisper/pull/175))
- **Stronger live blur and pixelate redaction previews.** Walkthrough screenshot redaction now previews against live screen backdrops with stronger blur/pixelation, fractional-DPI handling, and an opaque fallback when backdrop capture is unavailable. ([#174](https://github.com/Knuckles92/OpenWhisper/pull/174))
- **System-audio echo cancellation is now a standard feature** (beta labels removed), and Settings font-size transitions are faster and smoother.
- **Reorganized internal `services` modules into domain subpackages** (`ai`, `audio`, `cleanup`, `input`, `speech`, `storage`, `system`, `update`, `lifecycle`). ([#179](https://github.com/Knuckles92/OpenWhisper/pull/179))

### Fixed

- **Windows call detection toast no longer passes clicks through.** Replaced native window-opacity fade animations on the translucent toast with paint-level fades so hover and button clicks register reliably on Windows. ([#169](https://github.com/Knuckles92/OpenWhisper/pull/169))
- **Settings startup and tab-switch stability.** Guarded Settings responsive chrome sync during staged startup builds, stopped flashing child windows when loading Past Meetings, and kept the Walkthrough tab active when starting a walkthrough. ([#170](https://github.com/Knuckles92/OpenWhisper/pull/170))
- **On Omarchy, a detected call is offered inside the OpenWhisper window.** A tiling desktop does not let an app place a corner card, so the "Record this call?" offer, the "Recording…" notice and the end-of-call countdown now sit in the bottom-right corner of the main window with every button they have elsewhere, and wrap to fit a narrow tile. When the window is not in front, a desktop notification says so, and clicking it brings the window up. ([#176](https://github.com/Knuckles92/OpenWhisper/pull/176))
- **On Omarchy, large dialogs open on screen.** Hyprland centres a dialog over its parent window; next to a main window tiled into a half or a corner, a large dialog such as Settings or a saved transcript could open with its title or an edge off the monitor. OpenWhisper now moves such a dialog back onto the monitor as it opens. ([#176](https://github.com/Knuckles92/OpenWhisper/pull/176))
- **Labels with an ampersand show as written.** "Models & engines", "Notes & Insights", "Storage & folders", "Skip & finish now" and other buttons and menu items drew as "Models _engines" on Linux and lost the "&" on Windows. ([#176](https://github.com/Knuckles92/OpenWhisper/pull/176))
- **Quick Record's AI cleanup, Live preview and Echo cancel stay readable in a narrow window.** They move to their own line under the engine status when the window or a large font leaves no room beside it, where their labels used to be cut short. ([#176](https://github.com/Knuckles92/OpenWhisper/pull/176))
- **Logs, paths and code keep a fixed-width font on Omarchy.** ([#176](https://github.com/Knuckles92/OpenWhisper/pull/176))
- **Choosing a project folder from Send to opens over the window it was asked from** on a tiling desktop, not as a separate tile. ([#176](https://github.com/Knuckles92/OpenWhisper/pull/176))
- **Call detection's app list uses the full width of its Settings page.** Its hint sat beside it as a tile of its own and left the list half the page. ([#176](https://github.com/Knuckles92/OpenWhisper/pull/176))

## [2.9.05] - 2026-12-02

### Added

- **Lightweight Qt-only Meeting Mode with an optional Web UI toggle.** Meeting Mode now runs directly inside the desktop app by default without starting a local web server or opening a browser tab. Toggle **Web UI** on the Meeting Mode tab (or in **Settings → Meeting Mode → Dashboard**) before or during a meeting whenever you want the browser dashboard or guest link. The live Qt stage now streams speaker-attributed transcripts and speech previews, supports inline meeting titles and timestamped quick notes alongside live AI insights, shows an inline post-meeting recap, and opens finished reports in a tabbed native Meeting Reader. ([#166](https://github.com/Knuckles92/OpenWhisper/pull/166))
- **View and export logs from the Help menu.** Open **Help → View Logs…** or **Help → Export Logs…** to pick a date preset or custom range, search and filter by level, copy entries, or export a combined log file (with optional crash log), and use **Help → Open Logs Folder** to jump straight to the log directory. ([#163](https://github.com/Knuckles92/OpenWhisper/pull/163))

### Fixed

- **A meeting left running for hours no longer reports dropped audio.** After the computer slept, or the audio device stalled or changed, Meeting Mode could show "loopback audio blocks were dropped because recording storage fell behind" and mark the recording incomplete. Recording now discards the silence backlog Windows audio capture hands back after an outage, bridges a long gap without saving a silent chunk for every few seconds of it, and converts the session recording as it goes, so switching audio devices or ending a long meeting stays quick. ([#164](https://github.com/Knuckles92/OpenWhisper/pull/164))

## [2.9.04] - 2026-12-01

### Added

- **Resume an interrupted walkthrough.** In Saved Walkthroughs, continue recording from the recovered audio or finish the draft with the material already captured. Choose the matching WAV if it was saved separately. ([#162](https://github.com/Knuckles92/OpenWhisper/pull/162))
- **Export logs for a single day.** Run `OpenWhisper --export-log yesterday yesterday.txt` to collect retained application log entries across restarts and rotations. ([#162](https://github.com/Knuckles92/OpenWhisper/pull/162))
- **Edit saved meetings from the desktop.** Open **Edit meeting** from Past Meetings to rename the meeting, add or edit notes, name speakers, and reassign selected transcript segments. ([#159](https://github.com/Knuckles92/OpenWhisper/pull/159))

### Changed

- **The detected-call card is easier to read and to act on.** It slides in with a soft shadow that lifts it off dark call apps, and a thin bar shows how long it will stay; hovering an offer holds it open. The "Recording Zoom call" notice (or whichever app) now has a **Stop recording** button for calls that started automatically, and its subtitle no longer wraps onto a second line. The action rows no longer show a dark strip behind the buttons. ([#161](https://github.com/Knuckles92/OpenWhisper/pull/161))
- **Edit saved meeting speaker labels through MCP.** With **Control Meeting Mode** enabled, pass a finished local meeting's ID or ref to `update_meeting_transcript_or_speaker` to rename a speaker or reassign a transcript segment. ([#158](https://github.com/Knuckles92/OpenWhisper/pull/158))

## [2.9.03] - 2026-11-30

### Added

- **Client-Only edition and host-facilitated AI services.** Pair a lightweight Client-Only install with a Host Mode computer via deep-link invites, host download server, and role-aware Guided Setup, sharing remote speech, meeting AI, walkthrough write-ups, and synchronized walkthrough/meeting records across devices. ([#151](https://github.com/Knuckles92/OpenWhisper/pull/151))
- **An outside agent can run Meeting Mode's AI insights over MCP.** Choose **External MCP agent** as the meeting agent in **Settings → Models** (or disable the built-in notes agent for Pulses & MCP only), use one-click MCP agent invite setup, and let an agent connected over MCP handle live cards, the note taker, transcript cleanup, custom reports, and skippable post-meeting finalization. Its changes go through the same checks as the built-in agents, so cards you edited or pinned stay protected. Requires the opt-in **Act as Meeting Intelligence** permission (off by default) in **Settings → Automate → API & MCP**. If the agent doesn't finish final insights within 5 minutes, OpenWhisper finishes the meeting itself. ([#154](https://github.com/Knuckles92/OpenWhisper/pull/154))
- **OpenAI Decisions API (`gpt-6-luna`) support for Fast judgments.** Choose OpenAI Decisions alongside TypeSafe and OpenRouter in **Settings → Fast judgments**.
- **Human-friendly meeting references (`M-001`) and richer MCP meeting responses.** Local meetings now carry stable monotonic `M-001` references shown in Past Meetings and accepted across MCP/History API tools (`M-001`, `#001`, `latest`, `active`, or canonical `m_...` IDs). `list_meetings`, `get_meeting`, and `get_history_digest` now include `ref`, `display_title`, `duration_s`, `segment_count`, and `preview`, while `start_meeting` accepts distinct `title` and `intent` parameters and call detection seeds sensible default meeting titles.

### Fixed

- **Meeting setup checks the paired speech engine.** Setup shows the host and model when the host can transcribe meetings, checks where live speaker labels will come from, and checks the microphone before playing its own short tone to verify system audio. You can retry an unavailable host without repeating a successful audio check. ([#156](https://github.com/Knuckles92/OpenWhisper/pull/156))
- **Windows global shortcuts can recover without restarting OpenWhisper.** The periodic refresh and sleep recovery reinstall the native keyboard hook when Windows drops it. ([#157](https://github.com/Knuckles92/OpenWhisper/pull/157))
- **Packaged builds move off a yanked PyAV release.** The release pin moves from PyAV 18.1.0 to 18.1.1. PyPI yanked 18.1.0 for memory corruption (a double free) when decoding audio with custom channel layouts, and OpenWhisper decodes uploaded files and recordings through PyAV. Source installs keep the `av>=11,<19` range, which still resolves to PyAV 18. ([#150](https://github.com/Knuckles92/OpenWhisper/pull/150))
- **The downloadable Qwen3-ASR runtimes move off yanked PyAV releases too.** The Windows runtime goes from PyAV 18.1.0 to 18.1.1 and the Apple Silicon runtime from 19.0.1 to 19.0.2; PyPI yanked both older builds for the same double free. No other package in either runtime changes. Installed copies of these runtimes are offered an update. ([#150](https://github.com/Knuckles92/OpenWhisper/pull/150))
- **Canceling actions no longer lets a waiting one start.** When more actions were queued than can run at once, stopping a running quick answer or program freed its slot before the cancel reached the queue, so an action you had just canceled could start and then be stopped. Cancel now clears the waiting actions first. ([#152](https://github.com/Knuckles92/OpenWhisper/pull/152))
- **Qt invite hooks attach safely on the main thread.** Fixed a startup crash caused by attaching Qt invite hooks off the main thread. ([#153](https://github.com/Knuckles92/OpenWhisper/pull/153))

## [2.9.2] - 2026-11-28

### Added

- **Automatic call detection and auto-stop for Meeting Mode.** OpenWhisper now detects active calls across native apps (Zoom, Microsoft Teams, Slack, Discord, FaceTime, WhatsApp, Webex, and more) and supported browser meetings (Google Meet, Teams web, Zoom web, Jitsi, and others) on macOS, Windows, and Linux. Configure default and per-app/per-site policies (**Ask each time**, **Record automatically**, or **Don't offer**) and opt-in mute-safe auto-stop with a 30-second grace countdown in **Settings → Meeting Mode → Call detection**, with non-intrusive corner prompts. ([#145](https://github.com/Knuckles92/OpenWhisper/pull/145))
- **System-audio echo cancellation in Meeting Mode.** Loudspeaker bleed is now stripped from the microphone channel during live Meeting Mode capture and offline session re-decoding using GCC-PHAT lag alignment, headphone detection, and WebRTC AEC3 (`pywebrtc-audio`), while remaining headphone-safe and fail-open. ([#148](https://github.com/Knuckles92/OpenWhisper/pull/148))
- **Live meeting state and interactive controls in MCP.** Added `get_meeting_dashboard_state` (`GET /v1/meetings/live/state`) for full live or saved meeting snapshots and job progress, plus interactive live controls (gated by `CONTROL_MEETINGS`) to update meeting details, manage dashboard cards and Q&A inbox items, rename participants or reassign speakers, request live AI note adjustments or custom reports, and undo live edits. ([#146](https://github.com/Knuckles92/OpenWhisper/pull/146))
- **MCP tools for learned transcript cleanup rules.** Added read/write MCP tools (`list_cleanup_rules`, `add_cleanup_rule`, `update_cleanup_rule`, `remove_cleanup_rule`) so coding agents can inspect and manage learned cleanup rules from recent transcriptions, gated behind a dedicated opt-in **Manage learned cleanup rules** permission (off by default) in **Settings → Automate → API & MCP**. ([#147](https://github.com/Knuckles92/OpenWhisper/pull/147))

### Changed

- **Parakeet Unified EN 0.6B now supports Meeting Mode.** Windows x64 and Linux x86_64 installs using **Parakeet Unified EN 0.6B** for dictation now use it automatically for meetings (locally and via Host Mode), and it can be selected directly as a meeting engine, with stateless windowed live previews and sentence-level diarization segments. ([#149](https://github.com/Knuckles92/OpenWhisper/pull/149))

## [2.9.1] - 2026-11-27

### Added

- **AssemblyAI Dictation API as a speech endpoint.** Choose **AssemblyAI** under the **API** engine to upload recordings to `https://dictation.assemblyai.com/v1/transcribe` using an `ASSEMBLYAI_API_KEY` (saved in **Settings → App → API keys** or via environment/`.env`). Pick **Cleaned (default)** to insert `llm_response` (falling back to `text` when null) or **Verbatim** to insert `text`. Dictionary terms and selected language are sent via the JSON `config` part (`keyterms_prompt` and `language_codes`). ([#129](https://github.com/Knuckles92/OpenWhisper/issues/129))
- **Expanded MCP controls, skills, and history annotation tools.** Added MCP skills, history annotation tools, broader MCP app controls, and beta echo cancellation (`pywebrtc-audio`).
- **Batch progress for remote record transfers.** Remote record transfers now report batch progress during uploads.

### Changed

- **Performance and UX polish across backend, meeting, Qt desktop, and web UI.** Eliminated per-chunk temp-dir churn on live streaming ASR, added missing SQLite indexes (schema v20), kept the settings cache warm across writes, sped up meeting transcript matching and spool flushes, offloaded blocking Qt export/walkthrough/history I/O with loading states, improved 125–150% font scaling and friendly error messages, and reduced initial web UI bundle size while eliminating live preview render churn.

### Fixed

- **Interrupted post-meeting work settles cleanly at startup.** Unfinished post-meeting tasks from an earlier session are now settled automatically on launch.
- **MCP host-only addresses are clearly labeled.** Clarified when a configured MCP address only works on the local host.
- **Engine lease handoff race during warmup.** Prevented Meeting Mode engine leases during speech engine warmup from triggering spurious runtime consent prompts.

## [2.9.0] - 2026-11-25

### Added

- **Fourier 2B in Downloads.** Oruk's English fine-tune of Qwen3-ASR 1.7B is an optional **Qwen3-ASR** download on Windows x64 and Linux x86-64: the publisher's pinned 8-bit GGUF (2.19 GB), checked by size and SHA-256, with its model card for the attribution and CC BY-NC 4.0 notice. It is for noncommercial use: Downloads, Host Mode download prompts, and batch download prompts say so, and that commercial use needs a separate license from Oruk.

### Changed

- **Consistent secondary buttons and transparent wrappers in Settings and dialogs.** Meeting remote controls, context folder buttons, remote model/runtime actions, auto-paste setup, MCP retry, and collapsible card/dialog containers now match the Settings chrome without stray background seams or empty status gaps.

### Fixed

- **OpenWhisper no longer freezes after about a day on Linux/X11.** The five-minute refresh of the global shortcut hook left X server connections and threads behind, until the server refused new ones and the next refresh froze the app. A replaced hook now ends at once, even while nobody types. If the X server has no room for a new one, shortcuts keep working in the focused window and a later refresh restores the global ones. Dismissing a shortcut field without pressing a key no longer leaves its listener running. ([#141](https://github.com/Knuckles92/OpenWhisper/issues/141))
- **Cleanup reversals and snippet placeholders are validated more reliably.** Anchored cleanup reversals and validated snippet placeholder ordering.

## [2.8.99] - 2026-11-23

### Added

- **Use your own model with any local speech engine.** **Add custom…** in **Settings → Models & storage → Models & engines** now offers each engine with a runtime for this computer, alongside Whisper: choose a model file (a `.gguf` for Parakeet, Nemotron, Parakeet Unified, and Qwen3-ASR on Windows and Linux) or folder (Qwen3-ASR on a Mac, Moonshine, Parakeet MLX), give it a name, and pick it for that engine in **Voice model** or **Voice & speakers**. It loads from where it is, takes its engine's live-text and meeting support, and stays on this computer: a host never offers it to paired computers. Moonshine models now say their size instead of being told apart by name.

- **Send a walkthrough straight to a coding agent.** **Send to** on the walkthrough's ready card and in Review (also under **⋯**) opens a menu that adds the walkthrough to any of your open T3 Code threads across all projects (listed with what each is doing), starts a new T3 Code thread in a project, or opens a new Claude Code, Codex or OpenCode session in a project folder. The agent gets the instructions, your words and each screenshot's path, so nothing needs pasting or attaching. T3 Code is reached through its own `t3` command on this computer.

- **Import speech models already on your computer.** **Import existing models…** finds compatible models in common caches or a folder you choose and adds them to **Models & engines** without downloading another copy.
- **Choose how to redact walkthrough screenshots.** Cover sensitive areas with **Blackout**, **Blur**, or **Pixelate**, and preview the result while drawing.

### Changed

- **Speech models are grouped by family.** **Settings → Models & storage → Models & engines** shows models by family, with runtime choices and status alongside them. Switch to a paired host from the same view when the host allows model management.
- **Walkthrough Review uses one Copy menu.** Choose a format for a single copy, or star it to make it the default for the main button and the end of a recording.
- **macOS auto-paste setup can copy a troubleshooting prompt.** Share the prompt with a coding agent if Accessibility access still needs attention.

### Fixed

- **Recording saves tolerate slower disks.** OpenWhisper gives the recording journal more time to finish writing when disk activity delays it.

## [2.8.98] - 2026-11-21

### Changed

- **Downloads organizes speech models by engine and includes per-engine runtime settings.** **Settings → Downloads** now groups models under an engine rail with model counts, installed models, and optional components, showing runtime status and model details on demand. Device and Local Whisper quantization preferences previously under **Settings → Runtime** now live directly on each engine's Downloads view, with inline runtime installation and update progress.

### Fixed

- **Remote discovery shuts down cleanly.** Starting and stopping remote host discovery is now serialized against application shutdown to prevent race conditions on exit.

## [2.8.97] - 2026-11-20

### Changed

- **Qwen3-ASR uses the bundled speech runtime on Windows x64 and Linux x86_64.** If you previously downloaded Qwen3-ASR on Windows, your model selection carries over. Open **Settings → Downloads** for the one-time GGUF download (about 850 MB for 0.6B or 2.2 GB for 1.7B). The new runtime removes the SciPy dependency. Compatibility with Windows Smart App Control still depends on whether Windows trusts the bundled DLLs.
- **Manual walkthroughs can be annotated before taking a screenshot.** On desktops that support the floating toolbar, you can draw on the live desktop, choose a capture region or window where supported, and save the marked screenshot when ready. Recording feedback appears in the walkthrough panel.
- **Hugging Face telemetry is disabled** in the app and its worker processes.

## [2.8.95] - 2026-11-19

### Changed

- **Meeting audio checks show live levels** for the microphone and system audio, with a countdown while the check runs. Meeting Mode also shows the brief's character count and confirms when you copy a guest link or transcript.
- **Walkthroughs are easier to find and review.** Search the library, see the selected walkthrough in History, and zoom screenshots during review. OpenWhisper asks before discarding unsaved walkthrough edits when you quit.
- **Settings search and backups are easier to use.** Search takes you to the matching control, including options in collapsed remote settings. Automatic backup settings save as you change them and show feedback if a destination or schedule cannot be saved.

### Fixed

- **Dictation failures are easier to recover from.** Notifications tell you when a recording was kept in History or when a failed auto-paste left the transcript on the clipboard.
- **History and upload feedback are clearer.** History can show local results while paired-host records load, and failed file previews stay visible on the affected rows.
- **The tray reflects the current app state.** It shows the applicable Show or Hide action, enables copying the last original dictation when one is available, and reports active recordings, meetings, or walkthroughs in the tooltip.

## [2.8.94] - 2026-11-18

### Added

- **All-in-one offline installers for Windows and Linux** — alongside the slim installers, releases now ship `OpenWhisper-AllInOne-Setup-2.8.94.exe` (Windows x64) and `OpenWhisper-AllInOne-2.8.94-linux-{amd64.deb,x86_64.pkg.tar.zst}` (Debian/Ubuntu and Arch Linux). Each all-in-one package bundles both the `transcribe.cpp` speech runtime and the compact **Parakeet TDT-CTC 110M** English model (135 MB), so dictation, live preview, file uploads, and Meeting Mode work completely offline right after installation with zero extra downloads. Bundled models show an **Included** badge in Settings, appear as **Included and ready** in Guided Setup, and are preserved across future Windows in-app updates.
- **One-click non-English switching** — choosing a non-English language in Guided Setup or Settings while using Parakeet Unified now offers a direct **Switch to Whisper** path so multilingual users can switch immediately without hunting through engine menus.

### Changed

- **Parakeet Unified is now the default engine on Windows x64 and Linux x86_64** — fresh installs start with Parakeet Unified (`transcribe.cpp`, supporting Vulkan GPUs and CPU) bundled directly in the installer, removing the separate runtime download step. Existing installations keep whichever speech engine they already chose.
- **Live preview on by default for new installs** — brand-new installations using engines that share a single loaded decoder (Parakeet Unified on Windows/Linux and Parakeet MLX on Apple Silicon) now start with live streaming preview enabled out of the box, leaving existing installations untouched.

### Fixed

- **Clearer macOS auto-paste setup** — opening Accessibility Settings keeps the current permission entry intact. If an old entry stops working after an update, a separate **Repair old Accessibility entry…** action resets it, explains how to enable the current copy, and offers manual recovery if the reset fails. Settings Home now updates its permission warning while open. Release builds reject incomplete signing credentials and can require Developer ID signing to prevent accidental ad-hoc releases that lose permission across updates.

## [2.8.93] - 2026-11-15

### Changed

- **Settings opens quickly the first time** — the first opening after launch built the whole window while you waited, about 0.4 to 0.5 seconds, where every later opening took about 60 ms. OpenWhisper now builds the window a few seconds after launch, in pieces of under a tenth of a second each, and waits while you record or a meeting runs, so the first opening takes about 70 ms as well. Opening Settings before that has finished completes the build on the spot. The check of the operating system's credential store, which loaded about 80 ms of software the first time Settings asked whether a key was saved, now runs in the background at launch.

### Fixed

- **Auto-paste no longer stops silently after a macOS update** — macOS ties Accessibility access to the exact build, so an update could leave OpenWhisper switched on in System Settings while pasting quietly fell back to the clipboard. OpenWhisper now notices on launch that access it had is gone and reopens the auto-paste setup window, and **Open Accessibility Settings** removes the leftover entry first so the switch you turn on is the current one.

## [2.8.92] - 2026-11-12

### Fixed

- **Walkthrough write-ups no longer fail with "has been deleted"** — writing a walkthrough's PDF and Word documents could still stop with "Couldn't finish: wrapped C/C++ object of type QAbstractTextDocumentLayout has been deleted" (or QTextFrame or QTextTable), most often for a write-up with numbered or bulleted lists. The 2.8.9 fix only made it rarer. Qt objects that the documents are built from were freed on the background thread while the app was still due to hear about them, so a newer object at the same memory address could be taken for the freed one. Lists are now kept until their document is finished with, and finished documents are freed on the app's main thread, which hears about them straight away. In a test that writes a write-up with lists over and over, the first failure came within 25 PDF and Word pairs; none now in 1,200. A document no longer waits for a busy app before it is built, which used to add up to a quarter of a second to each one. The pages and Word files come out exactly as before.

## [2.8.91] - 2026-11-12

### Added

- **Beta updates** — turn on **Get beta updates** in **Settings → App → General → Updates** to be offered test releases a few days before everyone else. You get whichever of the newest beta and the newest regular release has the higher version, verified exactly like any release. Turning it off never downgrades: you keep the beta until a regular release with the same or a higher version is out. While GitHub's API is rate-limited, beta copies are offered regular releases only. Everyone who leaves it off sees exactly what they saw before. See [Beta releases](docs/beta-releases.md).
- **Claude Code or Codex for AI cleanup, when you have one** — the first time AI cleanup is on and you have not picked what runs it, OpenWhisper looks for Claude Code and Codex on this computer. If one is installed and signed in, it asks once whether cleanup should run through it, with the account you already use there and no API key. Say yes and it becomes the cleanup model; say no and cleanup stays on OpenRouter, and you are not asked again. Nothing switches without your answer, and a model you already chose is never touched. Change it any time in **Settings → AI cleanup**.

### Changed

- **Failures show up in the log** — problems that OpenWhisper used to work around silently, or only recorded at the debug level, are now written to the log with their cause: a dictation step that fell back to a default, a meeting agent or speech request that failed, a settings page that could not load or save something, and a paired computer's request that failed on the host. The app still carries on as before. Where an error could quote what you said or searched for, the log names the kind of error only. The same now holds for the settings pages, model and component downloads, the updater, shutdown, and the meeting engine and its audio capture.
- **Windows code signing in the release build** — when the repository has signing secrets (Azure Trusted Signing or a PFX certificate), the release build signs and timestamps `OpenWhisper.exe`, the updater, the uninstaller and the setup exe, verifies every signature, and records the result as `windows_signed` in the release's `BUILD-METADATA.json`. Without the secrets the build stays unsigned and says so. See [Windows code signing](docs/windows-signing.md).
- **Faster dictation with the API engine** — an upload used to start its helper process and load the OpenAI SDK only after you stopped speaking, which took over a second before any audio left for the speech server. That now happens while you speak, so the upload starts as soon as the recording stops: sent to a server on the same computer, a 10-second recording took 1.26 s before and 0.02 s after. Nothing is sent early. The helper only gets ready and the server is first contacted by the upload itself, so a recording you cancel still sends nothing; a helper that no upload uses closes after ten minutes. Uploading a file, or a dictation shorter than the second it takes to get ready, waits as before.
- **Every dictation is ready to transcribe sooner** — between the microphone closing and the speech engine getting your audio, a 10-second dictation spent about 60 ms and now spends about 15 ms. The recording's writer took up to 50 ms to notice the stop, the recording was written to disk twice to add its date tags, and the audio converter examined the first five seconds of every recording before reading it. The first two apply to every engine; the conversion applies to Parakeet, Nemotron, Qwen3-ASR, Moonshine and the Remote engine. The saved recording is the same file, byte for byte, and the audio the engine gets is unchanged.
- **A shared host answers paired computers sooner** — for every request from a paired computer, a dictation and each live preview update alike, the host copied all of its settings twice to check the pairing and the engine. With a long dictionary that took over 8 ms a request; it now takes well under a millisecond whatever the settings hold, and every request is still checked against the current pairing. Reading settings is five to seven times faster throughout the app.
- **A quicker first dictation** — Parakeet, Nemotron, Qwen3-ASR, Moonshine and the Remote engine load the audio converter when the engine is ready instead of during the first dictation. With the API engine and AI cleanup together, cleanup's software now loads in the background at startup, as it already did with the other engines, so the first cleaned-up dictation no longer waits most of a second for it.

### Fixed

- **Redactions clear with their screenshot in Auto Mode** — a redaction drawn on the live desktop stayed there until **Clear marks**, covering that spot in every later automatic screenshot. It now leaves with its screenshot like the highlighter and the other tools. Hold **Ctrl** (**Cmd** on macOS) or turn on **Keep marks** to keep one in place.
- **The drawing toolbar's × says when it has nothing to do** — in Auto Mode the **×** at the right of the drawing toolbar puts the selected tool down or cancels a screenshot that is counting down. With neither, clicking it did nothing and it looked no different. It is now dimmed then, and its tooltip points to **Cancel** and **Done** on the walkthrough column.
- **Saving a walkthrough when its write-up can't be redone** — in a saved walkthrough, **Save and redo write-up** saved your words and then, if the write-up failed or was cancelled, still showed them as unsaved. Saving again applied the same reordering twice, leaving screenshots beside the wrong words. The save now counts: the storyboard reloads what was saved and the notice says the write-up wasn't redone.
- **Saved Walkthroughs keeps its word about unsaved edits** — closing the library and choosing to discard your edits now discards them; before, they came back with the next **Open library**, which also showed an out-of-date list. **Refresh** asks once instead of twice. Setting **Keep walkthroughs** to **Forever** asks before dropping unsaved edits, and a retention change that couldn't be applied goes back to the saved choice.
- **Interrupted drafts say what is happening** — **Recover draft** now shows **Recovering…** and turns off after one click, and a refusal such as waiting for a write-up is shown. The line was hidden for drafts, so the button looked dead.
- **The Walkthrough tab and Saved Walkthroughs stay in step** — deleting or saving a walkthrough in one now updates the other, so the tab no longer shows a deleted walkthrough or saves stale words over a newer edit. The side panel's card also picks up the AI write-up's title and label as soon as the write-up lands, and deleting a walkthrough no longer ends with **Saved.**
- **Dictating while a walkthrough is written up** — a dictation started during a walkthrough's AI write-up now shows the recording overlay as usual, and cancelling it (or an error in it) no longer closes the walkthrough column, which took the write-up's **Cancel** with it.
- **Delayed drawings on two monitors** — in Auto Mode with a capture delay, drawing on a second monitor before the countdown ended replaced the first monitor's screenshot and wiped its marks. The first drawing is now captured at once and the second gets its own countdown and screenshot.
- **Smaller walkthrough recording fixes** — with a capture delay in Auto Mode, **Done** no longer waits out the countdown for a click's screenshot before finishing. The delay chip's **×** cancels only the screenshot and leaves your tool selected, and **Esc** while typing a label cancels a pending screenshot as it does elsewhere. **Draw** is dimmed while Auto Mode is paused, when it could do nothing. Picking from the Snap menu during the **In 3 seconds** countdown takes what you picked, not a region. **Cancel** with a screenshot still open drops that screenshot; it used to be kept for a moment, and could end up on the clipboard.
- **Opening Walkthrough or Meeting Mode resizes once** — switching to the Walkthrough or Meeting tab from a narrow window made the window puff up too tall and then shrink to its real size. It now goes straight to that size in one move.
- **Resizing a maximized window** — dragging an edge or the title bar of a maximized main window no longer makes it jump around the screen: the window leaves the maximized state where it stands and resizes or moves from there. The Restore button now really un-maximizes the window, and dragging the left edge outward stops at the widest size instead of sliding the window sideways.
- **Update check on every launch** — starting OpenWhisper now always asks GitHub for the latest release. Before, a launch within 4 hours of the last check skipped it, so a release published in between went unnoticed until later. The 4-hour spacing still applies while the app stays open, and a launch within an hour of a failed check still waits.
- **Hand-edited settings read the same everywhere** — an on/off setting saved as something other than `true` or `false` (for example `"auto_paste": "false"` typed into the settings file) was treated as on by some parts of the app and as its default by others, including the saved consent for AI insights in meetings. Every part now reads only a real `true` or `false` and otherwise uses the default. Settings the app saves itself are unaffected. The Settings window follows the same rule: a switch saved as something other than `true` or `false` shows its default, which is what the app uses, and a number saved as `Infinity` reads as its default and no longer raises an error.
- **A broken overlay no longer floods the log** — when the recording overlay could not draw, it logged the full error on every frame; it now logs it once.
- **Meeting setup checks system audio on the first try** — on Windows, **Check audio** in **Set up Meeting Mode** reported *System audio: Could not open* in a freshly started app, although meetings captured system audio fine; it only passed once a meeting had run. It now detects system audio straight away.
- **The meeting clock survives Pause** — the on-air clock on the Meeting tab jumped to 00:00 when you paused and counted up from zero after Resume. It now holds the meeting time while paused and carries on from it. Opening the Meeting tab after starting a meeting from the tray or a shortcut also shows the real elapsed time instead of starting at 00:00.
- **Quitting after a meeting no longer stalls** — with the meeting dashboard open in the browser, quitting could wait several seconds for the dashboard server to let go of the page's connection. It now closes within about a second.
- **A lasting meeting fault is reported once** — when something kept failing during a meeting (a microphone that would not open, the capture watchdog, speaker labels, the heartbeat), the log repeated the full error on every pass, as often as once a second. It now records the error the first time, keeps repeats out of the default log, and reports it again if it comes back after recovering.

## [2.8.9] - 2026-11-10

### Changed

- **Stats rows open their feature** — click a row under **Across OpenWhisper** in the Stats window, or focus it and press Space or Enter, to go where that feature lives: Meetings, Audio files and Walkthroughs bring the main window forward on their tab with the list of past items open, and Actions, Commands, Snippets and Dictionary open their page in Settings.
- **Stats covers the whole app** — the Stats window now has an **Across OpenWhisper** section with a row for each feature you have used: meetings (how many and how long), audio files, walkthroughs and their screenshots, actions and where they were sent, commands, snippets and the words they wrote for you, and dictionary corrections, each with a small trend for the chosen span. A new section splits your dictated words by kind of app, AI cleanup level and language. The layout is calmer: the words, their chart and the four key numbers share one card, hour and weekday are one grid, and the charts use one colour. Only words you dictate count toward the streak and the milestone, and the counts survive Clear history and deleting a meeting. Meetings, files and walkthroughs you already have are counted the first time Stats opens; a recording transcribed again from History is not counted as a file. Snippet, dictionary, action and screenshot counts start from this version.
- **A more thorough guided setup** — the **Record** step can now test your microphone: **Test** shows a live level bar and says whether it hears you, hears nothing, or couldn't open the microphone (nothing is recorded). The same step lets you choose between pressing the shortcut to start and stop and holding it to talk, and tells laptop users how to move the default shortcut off the number pad. **Download** on the speech engine row fetches the speech model, and the runtime it needs, without leaving setup: a progress bar shows how far along it is, the usual download and runtime questions still appear, and a failed download can be retried in place. The last page lists what is still missing (a speech model, which it can download too, and an API key for AI cleanup) and is titled **Almost ready** until the model is there. When you try a dictation on it, it confirms that it worked, shows your words even when auto-paste is off, and gives the reason when a dictation fails. The step tabs are clickable, Enter continues, and a setup you have already finished offers **Close** instead of **Skip setup**.
- **An up-to-date "New in OpenWhisper" note** — the note on **Settings → Home** now describes this release line: Walkthrough Auto Mode, drawing on the desktop, pasting a walkthrough into your agent, and the new Walkthrough and Meeting Mode tabs. It shows once more even if you dismissed the old one, and again whenever it is rewritten.
- **A new Meeting Mode tab** — the tab now has the Walkthrough tab's two sides. On the left, one column holds **Start Meeting**, where speech is recognised, the **AI insights** switch with the model it uses, and the optional **Meeting brief**. On the right, a stage shows what Meeting Mode does and your three newest meetings to open; an on-air card with the clock, **Pause** and **End** while a meeting runs (red while capturing, amber while paused), with **Open dashboard** and **Copy guest link** where Start was; and the wrap-up steps when it ends. The window keeps one size through all of it instead of changing height at each step. In a narrow window the column goes above the stage.
- **Start Meeting never leaves the Meeting Mode tab** — the left column now sets up the next meeting in every state except a live one, so **Start Meeting**, the **AI insights** details and the **Meeting brief** stay put while the last meeting's result is on the right. After a meeting whose final insights failed, Start files that meeting in Past Meetings and begins the next; the small **Start new meeting** link on the result card is gone and **Keep for later** is a proper button. While the last meeting is still wrapping up, Start is dimmed with a line saying why, then unlocks as soon as the wrap-up can continue in the background, and pressing it sends the wrap-up there for you.
- **Meetings use your dictation engine** — a meeting now transcribes with the engine and model chosen for dictation, so there is one speech engine to set up. To give meetings their own, choose **A different engine** under **Settings → Meeting Mode → Voice & speakers**; the **Runs on** and **Meeting speech model** fields appear only then. An install whose meetings already used a different engine or the paired computer keeps that choice. When the dictation engine can't transcribe meetings (the API engine, Qwen3-ASR, Parakeet Unified), meetings use the default meeting model, and Settings and the Meeting tab say so.
- **Faster Settings and Omarchy bar** — saving a setting and the bar's status updates no longer re-read every setting several times.

### Fixed

- **Walkthrough write-ups that failed with "has been deleted"** — writing or re-writing a walkthrough's PDF and Word documents could occasionally stop with "Couldn't finish: wrapped C/C++ object of type QTextFrame has been deleted" and leave the documents as they were. The documents are now built so that can't happen.
- **Settings chevrons in the light theme** — the sidebar chapters and the narrow-window page menu now use the same darker arrow as the rest of Settings, and follow a theme switch.
- **Settings follows the main window's engine** — changing the model, device or quantization on Quick Record or Upload File now shows in an open Settings window straight away, as a backend change already did.
- **Adding custom Whisper models** — **Add custom models…** on the Voice model pages opens again instead of doing nothing.
- **Remote engine on a Mac host** — installing or choosing the **Auto** (Apple GPU) runtime for Parakeet, Nemotron or Qwen from a paired computer no longer fails with an invalid request.
- **Meetings that end with missing audio** — when re-transcription succeeds on a meeting still waiting for recovery, the post-meeting steps now finish and say insights are waiting, instead of showing "Re-transcribing…" until the app quits. Recovering a meeting later keeps its real end time and duration.
- **Deleting or re-running a meeting too early** — a meeting whose post-meeting steps or report are still being written can no longer be deleted or have its speakers re-run until they finish.
- **A meeting's own "auto" Whisper model** — a meeting given its own Whisper model set to **auto** picks the model that fits this computer, rather than whichever model dictation is set to.
- **Guided setup** — no longer offers to download a speech model that is already on the computer when Local Whisper is set to **auto**.
- **Window position on a second monitor** — the window returns to the screen it was on instead of being moved to the main display at every launch and each time it comes back from the tray. The maximize button also shows the right state after a tray restore.
- **Cleanup profiles** — a profile you are still typing is saved when you leave Settings, like snippets, commands and actions.
- **Meeting dashboard** — the Handoff and Editorial report tabs are remembered after a reload; the timeline uses the same speaker colors as the transcript; words such as `snake_case_name` in a report are no longer italicized; renaming a meeting is not overwritten while you type; **Load older** activity is kept when the meeting updates.
- **Cancelled walkthroughs** — cancelling while the walkthrough is being written no longer leaves a hidden folder holding the Word document.
- **Deleting a speech model** — a leftover copy from an interrupted download can no longer bring the model back, and its disk space is released.
- **Automatic backups** — a backup folder inside the walkthrough captures folder is refused for scheduled runs, as it already was in Settings.
- **Update dialog** — the **Don't notify** and **Don't check automatically** choices are saved when changed after a failed download.
- **Settings search** — searching no longer fails on names containing characters such as "ß".
- **Custom meeting reports** — a report cut off at the size limit now says so.
- **Stability** — fixes for leaked helper processes and temporary files when a meeting agent fails to start, a local-model reload race, timers left running at shutdown, and tray **Show**/**Hide** running twice.

## [2.8.8] - 2026-11-09

### Changed

- **A new Walkthrough tab** — the tab is now two sides that never fold or move. On the left, one column holds **Start Walkthrough**, its shortcuts and every choice in the order a walkthrough uses them: **Capture** (Auto Mode, Capture delay, Minimize to tray), **Write-up** (the AI write-up, **Written by**, **Style**, **Follow my notes**, and **Edit the prompt…**, which opens the prompt beside the column) and **Copy** (**On finish, copy**). On the right, a stage shows the storyboard, a **Recording your walkthrough** card while one records, or, with none open, how a walkthrough works and your three newest walkthroughs to open. Settings no longer fold away behind **Change** when a walkthrough is open, the separate **When it finishes** summary is gone, and the window keeps one size whatever the stage shows. A missing or signed-out agent shows in amber on **Written by**. In a narrow window the column goes above the stage.

## [2.8.7] - 2026-11-08

### Fixed

- **macOS walkthrough permission retries** — repeated screenshot attempts no longer keep opening System Settings. The permission notice explains how to recover when recording access is already enabled, including after an app update.
- **Update downloads** — if GitHub's release download returns a temporary server error, OpenWhisper automatically tries GitHub's asset API for the same installer, preserving download resume and integrity checks.

## [2.8.6] - 2026-11-07

### Added

- **Paste a walkthrough into your agent with one shortcut** — **Ctrl+Shift+F12** pastes the latest completed walkthrough's PDF, then its instructions, without sending the message. Change **Paste latest walkthrough** under Hotkeys or Walkthroughs. Normal Ctrl+V keeps its usual behavior; changing windows or copying something else during the paste stops the follow-up text.
- **Walkthrough Agent copy** — choose **Agent** under **Copy when it finishes** to paste the PDF followed by instructions automatically when Auto-paste is enabled, including after AI write-up. With Auto-paste off, or with **Copy for agent** from a ready card or saved walkthrough, copy the instructions and attach the PDF separately.
- **Meeting Mode setup** — prepare missing speech runtimes and models, then check microphone and system audio before the first meeting on supported platforms and Linux preview hosts. Reopen the checks with **Meeting setup…**. Test audio is discarded; downloads require a click and respect offline settings.
- **Walkthrough Auto Mode on macOS** — capture left and right clicks outside OpenWhisper and draw on the live desktop, with pinned marks, Retina and external displays, and focus returned to the app you were showing. Turn on **Auto Mode** under **Start Walkthrough**; macOS needs Screen Recording permission. Hold **Cmd** to pin an individual mark.
- **More screenshot drawing tools** — draw ellipses with **O** and opaque redactions with **R**. Hold **Shift** for squares, circles, or arrows aligned to 45° angles. **Infill** adds a light tint to new boxes and ellipses and remembers your choice. In Auto Mode, redactions stay until **Clear marks**.
- **Delayed walkthrough screenshots** — choose a capture delay and add several marks before the screenshot is taken. Each completed mark restarts the countdown; drawing or typing waits until you finish. Select a region to limit automatic screenshots.

### Changed

- **Meeting speech model defaults** — Meeting Mode uses your selected native Parakeet model on compatible computers when no meeting-specific model has been saved.
- **Screenshot toolbar on smaller screens** — drawing controls wrap into rows to fit the available width.

### Fixed

- **Walkthrough copy tooltips** — fixed an error loading Walkthrough. Copy choices and actions now share wrapped hints that explain automatic delivery and manual copying; ready-card hints also work while another app has focus.
- **Walkthrough toolbar flashing on macOS** — automatic screenshots on macOS 14 and later exclude the drawing toolbar, live canvas, and recording controls without briefly hiding them after each click.
- **Walkthrough drawing cursor on macOS** — the crosshair and text cursor stay visible after repeated Auto Mode screenshots while the drawing tool remains selected.
- **Temporary walkthrough marks** — marks stay visible during a delayed screenshot countdown and disappear from the desktop after a successful capture. Kept and individually pinned marks stay in place.

## [2.8.5] - 2026-11-06

### Added

- **Walkthrough Auto Mode on Windows** — capture screenshots automatically after clicks while you narrate. Draw arrows, boxes, highlights, or text on the live desktop to capture an annotated screenshot. **Keep marks** pins annotations for later screenshots and remembers your preference between walkthroughs.
- **Screenshot edge snapping** — snap a capture region, arrow, or box to window edges on Windows and macOS. Toggle snapping with **S**.
- **Recording-aware host updates** — paired Quick Record clients report recording activity even with live preview off. Omarchy updaters can reserve the host for a restart once local and remote speech activity has finished.

### Changed

- **Source setup uses uv** — run `uv sync --locked` to install dependencies in `.venv/`. The `ow` and `openwhisper` launchers look there first and fall back to `venv/` for existing pip setups.
- **Meeting Mode layout** — recording controls lead while a meeting is active, and finalization actions appear together when it ends.
- **Quick Record window sizing** — the window grows and shrinks with the wrapped transcript.

### Fixed

- **Retry failed recordings from History** — if Quick Record loses its remote speech engine before transcription, the recording overlay shows up to three reconnect attempts within 12 seconds. A failed transcription keeps its audio in History with **Retry transcription**. A successful retry fills in the same entry, ready to copy.
- **Remote meeting engine recovery** — Meeting Mode can resume transcription after the paired speech engine reloads.
- **Meeting platform notice** — the notice stays inside the Meeting Mode tab during startup.

## [2.8.4] - 2026-11-05

### Added
- **A backup agent for AI insights** — pick Claude Code, Codex or OpenCode as the **Backup agent** in **Settings → Meeting Mode → Intelligence**. If AI insights stop working during a meeting, or can't start, it takes over, catches up on the meeting and writes the final report. It's off until you choose one, because the backup receives the transcript through its own sign-in. The dashboard tells you it took over and why, and when a provider rejects your API key the message now says so instead of only "offline".
- **Parakeet Unified, an English engine with readable live text** — pick **Parakeet Unified** as the engine, then download the model and the transcribe.cpp runtime in **Downloads**. It got fewer words wrong than Parakeet v3 in testing, and on Auto it runs on a dedicated GPU from any vendor through Vulkan, or else on the CPU. With live preview on, words appear about 2 seconds into speaking and follow the model's own stream, short dictations included. Parakeet v3's preview re-decodes 3-second windows, so it shows nothing for a dictation under 3 seconds and got over half the words wrong in testing. The final text still comes from decoding the saved recording. A dictation of 30 seconds or more pastes the stream's own final text instead, ready about 0.3 seconds after you stop, as long as the stream heard all of the recording. English only, on Windows x64 and Linux x86_64. Parakeet v3 stays the engine for other languages.
- **Controls on the walkthrough column** — the column at the screen's edge now runs the walkthrough: **Snap**, **Hold for note**, **Undo** (takes the newest screenshot out; its words stay), **Pause**, **Cancel** and **Done**. Screenshots are numbered with when you took them (**2 · 0:35**), and what you're saying sits in an open slot until the next screenshot closes it. Hover a screenshot to move it up or down, or remove it: its words always go with it, and a removed screenshot's words join the section after it. The column never takes the focus from the app you're showing; drag it by anything that isn't a button, and scroll it to reach older screenshots.
- **A Snap menu** — the **▾** beside Snap picks what it takes: a **Region** you draw, the **Window under the pointer** (Windows and macOS), the **Whole screen**, or a region **In 3 seconds**, which counts down and then freezes the screen so you can open a menu first. Picking one takes it at once; Snap and the Screenshot shortcut repeat it from then on, in later walkthroughs too.
- **Hold for note** — hold it while you talk, and what you say goes to the AI write-up as an instruction instead of into the document. It shows as a purple row, **Note for the agent · not in the document**, and the agent gets each note with where you said it. Notes are saved with the walkthrough, never in its documents, so **Retry AI write-up**, **Save and redo write-up** and **Recover draft** follow them too, and the storyboard shows each on its row. It works while **AI write-up** is on.
- **Pause a walkthrough** — **Pause** stops recording until you resume; nothing is recorded meanwhile, and screenshots kept afterwards still line up with your words. Done while paused finishes at once.
- **The last walkthrough, right on the Walkthrough tab** — under the start button, the newest walkthrough shows as a storyboard: each screenshot beside its words, with **Copy PDF**, **Copy Markdown**, **Copy Word**, the PDF as a chip to drag into any app, and **Open PDF**. A walkthrough that finishes shows there at once, a card clicked in the Walkthroughs side panel opens there, and the ready card's **Review** brings the window up on it. Beside the start button, **When it finishes** says what's copied, whether an agent writes it up, and whether the window goes to the tray; with a walkthrough to show, the choices themselves fold away and its **Change** opens them in the same card (**Done** folds them again). In a narrow window the summary moves under the button. The window widens to fit the storyboard, giving the width back on the next tab. Screenshots grow with the room they have, and in a narrow window **Open PDF** moves below the copy buttons instead of being cut off. The **×** beside its title closes it, putting the tab back as it was before any walkthrough; it stays closed, after a restart too, until a newer walkthrough finishes, and opens again from the side panel.
- **Reorder a walkthrough** — drag a row by its grip, or press Alt+Up / Alt+Down in its words, to move a screenshot and the words that led to it; saving rebuilds the PDF, Word document and Markdown in the new order.
- **Write-up styles** — the AI write-up's starting points (**Walkthrough**, **Step-by-step guide**, **Bug report**, **Design feedback**, **Task for an agent**) are now styles you keep. Pick **New style…** at the end of the Walkthrough tab's **Start from** menu to name one and write its prompt, or type your own prompt in the box and **Save as style…**; pick a style and **Delete style** to remove it (its words stay in the box). Saving under a name you already have replaces it, and **Walkthrough** is always there.
- **Redo a write-up another way** — the storyboard's **⋯** menu has **Redo as**, listing every style, and **Redo with a new prompt…**, where you type what this write-up should be, start from any style, and optionally name it to keep it as a style. Either one writes up only this walkthrough; your prompt for new walkthroughs doesn't change. A walkthrough not yet written up offers **Write up as** and **Write up with a new prompt…**.
- **Edit an AI write-up** — a written-up walkthrough opens on its write-up, cut into rows at its screenshots, with a switch to **As spoken**. Edit or reorder the write-up and save to rebuild its PDF and Word document; Copy and Open use the version shown. Saving edits to the words as spoken offers **Save and redo write-up**.
- **Every write-up is kept** — redoing a walkthrough's write-up, from the More menu or after saving edits to the words as spoken, keeps the one before it, and saving the words as spoken never deletes a write-up. Once there's more than one, a **Version 3 of 3 ▾** picker under the date opens any of them; Copy, Open and Save use the version shown, and the newest is what the side panel copies.
- **Copy one screenshot from a walkthrough** — each screenshot in the storyboard has a copy button in its top-right corner. It copies just that screenshot, as a fresh snap is copied: the picture for apps that take images, the file for chat apps and file managers, and its path for a terminal. Clicking the screenshot itself still opens it, and copying one doesn't wait for unsaved edits.

### Changed
- **A tidier, more consistent look** — Settings, Stats and the export dialogs now use the main window's greys, and every Settings dropdown has the same outlined look. The Start buttons on Quick Record, Walkthrough and Meeting Mode match. Dialog buttons, the guided setup's included, share one style and height, and Delete is red. Consent dialogs show their whole text. Switches sit at the right edge, and a disabled one is grey instead of looking on. Cards no longer turn blue when switched on. Badges, empty states, section headings, card headings, checkboxes and agent tiles each have one look. Sidebar names match page titles ("Apps & styles", "AI cleanup", "Profiles", "Voice & speakers", "Dashboard", "Intelligence"). Every hotkey row has a Clear button, and the title bar draws its own minimize, maximize and close icons.
- **Every shortcut on the Hotkeys page** — **Settings → Hotkeys** now lists all of them: the Walkthrough and Screenshot shortcuts, and every profile, transform and action (the Agent hotkey too) with its shortcut. Click a box to set one or **Clear** to remove it, with the same checks as its own page; a row says when its shortcut does nothing because something else uses it or the action is off. Each group links to its own page, and those pages still change their shortcuts too. **Reset to defaults** sits under OpenWhisper's own shortcuts and leaves yours alone.
- **No recording pill beside the walkthrough column** — while the column shows a walkthrough, recording or being written, the recording overlay stays hidden, since it only repeated it; notices still appear. On Wayland, which has no column, the overlay keeps its Snap and Done.
- **Device says GPU, not cuda** — the Device dropdowns now read **Auto**, **GPU** and **CPU**, and the host views say GPU instead of NVIDIA GPU. GPU was always the graphics card, whatever runs on it: Parakeet Unified uses a card from any vendor through Vulkan. Saved choices carry over.
- **Saved Walkthroughs uses the same storyboard** — screenshots now sit beside their words instead of below them, and clicking one opens the full picture.

### Fixed
- **The AI write-up / As spoken switch no longer greys out** — after writing a walkthrough up from the More menu, or any save, the switch, the close button and **Save and redo write-up** stayed disabled until the walkthrough was opened again.
- **Dictation works while an AI write-up runs** — redoing a write-up, or saving and redoing one, no longer turns the dictation shortcut away ("Wait for backup or restore preparation to finish") or greys out the window. Neither does the write-up that follows a walkthrough: the walkthrough's job ends once its words are saved, and the document is copied when the agent is done. **Cancel** during that write-up now keeps the walkthrough as spoken instead of deleting it, since its words are already in History.
- **Meetings transcribe while the speaker model is still loading** — the words on screen used to wait for speaker separation: on a slow or blocked internet connection the speaker model download could take minutes, and the meeting showed no transcript the whole time even though the audio was being captured. Speaker separation now gets ready on its own in the background, so transcription starts at once. System-audio lines spoken before it is ready stay on Me / Others.
- **Windows meetings keep speaker separation when no console is attached** — starting a meeting downloads the speaker model in the background, and that download's progress bar wrote to a console the windowed app doesn't have, so it always failed with "Could not download the speaker model: 'NoneType' object has no attribute 'write'." and meetings fell back to Me / Others while transcription waited behind it. The download now runs with its progress bar disabled, the same way the speech worker and the transcription-model downloads already do. The windowed app also starts with harmless stand-in outputs when there is no console, so a stray print or progress bar from any library can no longer break a feature that way.

## [2.8.3] - 2026-10-28

### Changed
- **Restoring the clipboard after a paste is now off by default** — on a fresh install, the transcript stays on the clipboard after OpenWhisper pastes it, so you can paste it again. Turn on **Settings → General → Output → Restore the clipboard after pasting** to put back what you had copied instead. If you already turned it on, it stays on.

## [2.8.2] - 2026-10-28

### Added
- **A Walkthrough tab in the main window** — between Upload File and Meeting Mode. It starts and finishes walkthroughs (with Cancel while one records), shows the Walkthrough and Screenshot shortcuts, and chooses what's copied when one finishes. The AI write-up has a switch and a card each for Claude Code, Codex and OpenCode that says whether it's installed; picking one turns the write-up on. While it's on, the card opens a **Prompt** area: the words the agent is given, editable in place, a **Start from** menu of presets (Walkthrough, Step-by-step guide, Bug report, Design feedback, Task for an agent) and **Follow notes I leave for the agent**. While the tab is open, the side panel turns from History into **Walkthroughs**: a card for each one with its title, first screenshot and length, newest first, searchable, and opening in Saved Walkthroughs. A walkthrough brings the tab to the front while it records. Quick Record is back to Start Recording, Stop and Cancel. The tab you last had open still opens at launch.

- **Walkthroughs as Word documents** — every walkthrough and AI write-up is now also saved as a `.docx` beside its PDF, with the same words, screenshots, fonts, colours and paper size, so it can be edited in Word. Word keeps each screenshot on the page with its words and caption, and a write-up's headings, lists, links, quotes, code and tables come through. **Word** joins the copy choices on the Walkthrough tab and in **Settings → Dictation → Walkthroughs**, and the ready card's menu and Saved Walkthroughs' **⋯** menu add **Copy Word document** and **Open Word document**. Walkthroughs finished before this get theirs when you save them in Review.
- **Minimize to tray when a walkthrough starts** — a checkbox on the Walkthrough tab, off by default. Ticked, the main window goes to the tray as soon as a walkthrough starts, from the tab, the shortcut or the tray, so it's out of the way of what you're showing. It stays there when the walkthrough finishes; open it from the tray icon.

### Changed
- **Walkthroughs copy the PDF by default** — a finished walkthrough now puts just the PDF on the clipboard unless you chose otherwise, since a PDF is what most agents take best; **PDF and Markdown copy** is still in **Settings → Dictation → Walkthroughs** and the Walkthrough tab. The walkthrough library's header puts **Copy PDF** first as the main button. **Copy for agent** is now **Copy Markdown**, with a tooltip saying it includes a file link to each screenshot; the ready card's menu, the Walkthrough tab and **Settings → Dictation → Walkthroughs** use the same names (**PDF + Markdown**, **Markdown copy**).

### Fixed
- **Meeting Mode says why speakers fell back to Me / Others** ([#78](https://github.com/Knuckles92/OpenWhisper/issues/78)) — a failed speaker model download used to leave every meeting on Me / Others with only a generic banner. The meeting banner and Getting started now give the reason (network error, Hugging Face set to Never connect, a refused download, a model that won't load, speaker identification turned off), and no banner shows while speaker separation is still starting. **Settings → Meeting Mode → Meeting voice & speakers** shows whether the model is ready, not downloaded yet, blocked, or failed last time and why, with a **Download now** button, and notes that speakers are told apart on system audio only.
- **A write-up's table no longer starts a line low** — when a code block or quote came right before a table, the table's first heading sat a line below the others in the PDF.
- **Every tab fits the window to its content** — Quick Record, Upload File and the Walkthrough tab now size the window's height to what they show, as Meeting Mode already did, so none leaves blank space below its cards or needs a scrollbar. The window grows and shrinks smoothly when you switch tabs or a section appears or goes, such as the Walkthrough tab's prompt or a result's stats. An open transcript still keeps the height you drag it to.
- **Settings no longer puts back a write-up prompt changed elsewhere** — leaving the **Instructions** box on **Settings → Dictation → Walkthroughs** saved whatever it showed, even untouched, so it could undo a prompt chosen on the Walkthrough tab in the meantime. It now saves only what you type there.
- **The walkthrough overlay keeps its look clear of Snap and Done** — while a walkthrough records, the look now sits in its own band under the Walkthrough badge, Snap and Done instead of behind them, and Transcribing and Cleaning up stay clear of the badge too. With live preview words, the dot, clock and small look get a line of their own under the buttons, where before only the clock fit. The Hands-free badge and language chip get the same clear row.

## [2.8.01] - 2026-10-25

### Added
- **A Stats button in the main window** — next to Settings and Quit, opening the same Stats window as **View → Stats** and the tray menu. Compact mode leaves it out to fit; the tray menu still has Stats.
- **A Live preview layout setting** — **Settings → Appearance → Overlay** chooses where the recording overlay's look goes once live preview words appear. **Header**, the default, shrinks it into a slim row above the words with the live dot, the clock and a small copy of the look between the Hands-free badge and the language chip. **Footer** keeps it full size under the words. Before, the look stayed in the top band, where the badge and chip covered it and the dot and clock disappeared.

### Changed
- **Stats, redesigned** — switch between the last 7 days, the last 30 days and all time. A banner shows your words for the span, how they compare with the span before, the time you saved over typing at 40 wpm, and your progress to the next word milestone. Cards show speaking pace (and how much faster than typing it is), dictations with their average length and commands, words AI cleanup changed, and your day streak with your best. New sections chart words per day or per month with an average line, when you dictate by hour and weekday, top apps with their share of your words, and a year of activity as a square per day. The window updates while open as dictations are saved, and every chart has hover details and text for screen readers.
- **Bars is the default recording overlay** — new installs start with the scrolling level meter instead of Ribbon. A look you already picked in **Settings → Appearance** stays.
- **Cleaning up shows text being tidied** — the recording overlay's Cleaning up and Rewriting stages draw three lines of scribbled words that a purple caret straightens, line by line, until the text lands. After Transcribing, your look's finish fades under the lines and the label rises in, instead of cutting to static sparkles.
- **Keychain prompts explain Always Allow on macOS** — the API keys page and the README's macOS permissions section now say to choose **Always Allow** when macOS asks to use your Keychain. **Allow** covers one read, so macOS asked again at every launch.
- **The overlay preview in Settings gives Processing and Transcribing time to read** — each stage now lasts 1.8 s, and the preview pauses for a second before it starts again, so Transcribing no longer flashes past.

### Fixed
- **Quick Record no longer cuts off its controls** — the walkthrough buttons made the tab taller than the window's default and minimum heights, clipping the Command Mode and Walkthrough settings links. The window now opens taller, and a saved shorter size grows to fit.
- **Settings opens quickly again with an installed agent for AI cleanup** — OpenWhisper checks the agent in the background and remembers it, instead of starting it twice on every check while the window waits. Reopening Settings takes under 0.1 s instead of over a second, the first open about 1 s instead of 3 s, and switching back to the main window or starting a transform no longer pauses.
- **Settings opens in about 0.6 s** — installed runtimes are measured in the background at launch rather than when Settings first opens, the speech model catalog is read once, icons are drawn once, and unchanged controls are no longer restyled.
- **Downloads no longer redraw all of Settings at every percent** — a running download updates only its progress caption.
- **Turning sharing on or off and changing its port no longer freeze the window** — the server stops and starts in the background, so stopping while computers are connected doesn't hold up the page, and the port waits for the arrows to settle instead of restarting the server on every click.

## [2.8.0] - 2026-10-24

### Added
- **Thinking levels that match each model** — AI cleanup and meeting AI insights list the levels the chosen runner accepts: Claude Code up to Max, each Codex model's own (up to Ultra), and the levels an API model's catalog entry allows, from Minimal to Max. A saved level a model lacks runs at the nearest one it takes, and Settings says so. Meeting Mode's **Insights model** card is now one card for agents and Pi alike, with separate levels for live passes and the final report (Low and Medium by default, as before); Pi and OpenCode SDK still think at Medium.
- **AI cleanup through your installed coding agent** — choose Claude Code, Codex, or OpenCode in **Settings → AI cleanup**, with its own model or default and existing sign-in. Standard dictation and cleanup profiles use the same choice. One **Cleanup model** card holds the chosen agent's or endpoint's model and the **Thinking level**. Agents receive text and cleanup instructions with tools disabled; cancellation stops the run, and a failed run keeps the original transcript.
- **Walkthrough screenshots on macOS** — the recording overlay's **Snap** and **Done**, the menu bar's **Take Screenshot**, and the Screenshot shortcut now work on macOS. Snap freezes every display, covering the menu bar and Dock, and full-screen apps too. When you finish or cancel, the app you were working in gets the focus back. Clicking Snap, Done, or the language chip no longer takes the focus from the app you're dictating into. Snap briefly hides the recording overlay and walkthrough column for capture, then restores them while you draw; other apps' recordings and shares can include them. The first snap asks for Screen Recording permission. Grant it in System Settings, then reopen OpenWhisper.

### Fixed
- **Quick Record fits the minimum window height** — the Walkthrough settings link shares the Command Mode row, keeping all recording controls visible without scrolling.
- **Keep translucent walkthrough overlays out of Mac screenshots** — capture waits for the animated pill and live column to leave the composed frame before freezing the screen.
- **Walkthrough cards stay visible on macOS** — the live screenshot column and finished-document card no longer hide when you work in another app.
- **Retry remote pairing after denying Keychain access** — a failed connection-key save now offers **Retry Keychain access**, **Open Keychain Access**, and steps to allow access on macOS. Retrying finishes the connection the host already approved without another code or approval, even after closing and reopening Settings while OpenWhisper stays running. Other platforms offer **Retry saving key** for their credential store.
- **A source checkout and the installed app no longer unpair each other** — both saved their remote-engine connection key under one Keychain entry while keeping separate pairings, so pairing one overwrote the other's key and the host then rejected it as "isn't paired with the host anymore." A checkout with its own data folder now pairs as a separate device with its own key; the installed app keeps its existing one.
- **Include an omitted walkthrough screenshot again** — a screenshot you unchecked in **Saved Walkthroughs** now stays listed, faded, with its switch, so a later **Save review** can put it back. Before, it disappeared from Review after saving even though its PNG was kept. Screenshots omitted in 2.7.9 aren't remembered and stay out.

## [2.7.9] - 2026-10-23

### Added
- **Review, recover, and reuse saved walkthroughs** — Quick Record's **Saved Walkthroughs…** lets you correct each section, omit screenshots, regenerate the document, retry an AI write-up without recording again, and explicitly copy Markdown for an agent or the PDF file. Interrupted recordings checkpoint screenshot timing and reconnect to recovered audio after restart. Backups include captures by default; opt-in retention removes only completed walkthroughs, with drafts and unrelated files protected.
- **Leave notes for the agent while you record a walkthrough** — with the AI write-up on, turn on **Follow notes left for the agent** in **Settings → Dictation → Walkthroughs** and say things like "note for the agent: make the text purple" or "for whoever writes this up, skip the setup part" while you talk. The agent follows the note instead of writing it into the document. Notes can change only what the write-up says and how it looks, including its text and heading colours and font, which now carry into the write-up's PDF. It is off by default, and the as-spoken files still keep every word.
- **The overlay's Snap and Done show their shortcuts** — while a walkthrough records, hovering Snap on the recording overlay shows your Screenshot shortcut, and Done shows your Walkthrough shortcut, in the same pill the main window uses. Nothing shows for a shortcut you haven't set.

### Changed
- **The recording overlay waits in the top-left corner during a walkthrough** — it moves there when the walkthrough starts and stays for the whole recording unless you drag it somewhere else. While you draw a screenshot it stays in sight above the dimmed screen, still animating, instead of disappearing under it, then goes back to where you had it. It still never appears in the screenshot itself.

### Fixed
- **Screenshots work on every monitor** — the Screenshot shortcut used to freeze only the monitor under the pointer, so you couldn't select anything on your other monitors. Now every monitor is frozen and you can select on any of them. Starting a selection on one monitor clears the selection on the others. Hyprland still covers only the focused monitor.

## [2.7.8] - 2026-10-23

### Added
- **Have your coding agent write your walkthroughs up** — turn on **AI write-up** in **Settings → Dictation → Walkthroughs**, choose Claude Code, Codex or OpenCode, and when a walkthrough finishes it lays out a cleaner document with a title, tidy wording, and each screenshot where it helps most. That write-up is what gets copied, in the same PDF style. The instructions are a loose default you can replace with your own. Claude Code reads the walkthrough's PDF and can read only that folder; Codex and OpenCode read no files at all and are sent the words and screenshots instead, so their model must take images. Each runs on your own plan. The as-spoken PDF is always kept, and if the write-up fails the walkthrough is copied as spoken with the reason in the status.

### Changed
- **Walkthroughs have their own Settings page** — **Settings → Dictation → Walkthroughs** now holds the Walkthrough and Screenshot shortcuts, how the document looks, and the AI write-up, which were spread across General and Hotkeys. Hotkeys links to it.

### Fixed
- **A screenshot that can't be saved no longer closes the app** — when the captures folder couldn't be written to (read-only, or a failing disk), keeping a walkthrough screenshot quit OpenWhisper at once and lost the walkthrough. It now says the screenshot couldn't be saved and the walkthrough keeps recording. A plain screenshot is still copied and says its file couldn't be saved.
- **A full disk no longer throws away a walkthrough's words** — when the document couldn't be written, the transcribed words were lost along with it. They are now copied and kept in History, and the status says the document couldn't be saved. A screenshot whose file couldn't be written no longer leaves a broken file behind, and the status says how many were left out.
- **A dictation sent to a busy host waits instead of failing** — when a Host Mode computer was busy with other computers' work, a paired computer's dictation failed at once and was lost, even though the host asked it to try again in a second. It now waits for room for up to a minute and a half, and Cancel still stops it right away.
- **Shortcuts no longer type into the app you're dictating into on Linux (X11)** — the default Num * dictation shortcut also typed a `*`, so every dictation started with `**`, and Num − left a `-`. OpenWhisper now takes its shortcuts' key presses for itself. A shortcut another program already owns still works as before, and shortcut fields in Settings still receive every key.
- **An empty walkthrough no longer leaves the column stuck on "Writing it up…"** — finishing a walkthrough with no screenshots and no words now closes the column and writes no empty document.
- **Linux no longer stays on the splash when the system keyring does not answer** — a Secret Service that accepts D-Bus calls but never replies (a locked GNOME Keyring or KWallet waiting for an unlock prompt that never appears) used to block "Creating interface…" forever, even with API transcription and MCP off. Lookups now give up after a few seconds (an unlock prompt the user is answering still gets two minutes), the window opens without saved keys, the status line and Settings → API keys explain that the keyring did not respond, and keys from the environment or `.env` still work.
- **Launching OpenWhisper again on Linux brings the existing window forward** — opening the app from the menu or running `openwhisper` while it is already running, including minimized to the tray, now shows that window instead of starting a second copy. Two copies were both recording the same shortcut into the same file, which created two History entries with garbled transcripts. Windows and macOS are unchanged.
- **A failed AI write-up now says why** — when the walkthrough's write-up agent wasn't installed or failed, the reason was cut off in the status line and only readable in a tooltip, and it pointed to Settings → Meeting Mode, which doesn't choose that agent. The Ready card now shows the whole reason, the status line starts with "Write-up failed", the hint points to Settings → Dictation → Walkthroughs, and that page's agent list marks agents that aren't installed.
- **A dictation or Walkthrough shortcut pressed while a transcription is still running now says so next to the pointer** — it used to update only the status line in the main window, so a hotkey during an upload or while the previous walkthrough still said Transcribing… was silently ignored. The next press then started a recording when the user meant to stop one. The overlay already on screen keeps going and shows the reason; if nothing is up, a notice appears by the pointer.
- **Local Whisper works after a README source install** — `pip install -r requirements.txt` was pulling PyAV 19, and every transcription then failed with `open() got an unexpected keyword argument 'metadata_errors'`. Source installs now stay on PyAV 18, the same as the packaged release.
- **Esc no longer becomes a system-wide shortcut while editing one** — backing out of a shortcut field with Esc (Walkthrough, Screenshot, and the other Hotkeys fields on X11/Windows) cancels capture and keeps the previous shortcut. It had been saved as Esc, so every later Esc started a walkthrough or screenshot. Command Mode on the Commands page already cancelled correctly.
- **API & MCP Retry works after the credential store appears** — turning on API & MCP with no Secret Service said "Unlock your system credential store" and Retry kept failing even after GNOME Keyring or KWallet was running; only a restart worked. The page now says no store was found and what to install or start, and Retry (or toggling the switch) looks again.
- **Stopping a multi-file upload no longer leaves a file "Working"** — with two or more files queued, Stop canceled the job and brought Transcribe back, but the file that was running kept its blue Working badge and highlight. That file now shows Stopped; files that already finished stay Done, and files that had not started stay Queued.

## [2.7.7] - 2026-10-22

### Added
- **Walkthroughs: explain something out loud while you take screenshots, then paste one file into your agent** — press the **Walkthrough** shortcut and start talking. Press **Screenshot** whenever you want to show something: the screen freezes, you drag out the part that matters and mark it up with an arrow, box, pen, highlighter, text or numbered steps, and the recording keeps going the whole time. Press **Walkthrough** again and OpenWhisper writes one document with your words and screenshots in order, each screenshot right after what you said about it, and copies it: chat apps take it as a PDF, and terminal agents such as Claude Code or Codex get the Markdown with each screenshot's path. A card in the corner opens it, shows it in its folder, or lets you drag it into any app. Each part between screenshots is transcribed on its own with your usual voice model, dictionary and AI cleanup, and is cut at a pause so no word is split. Walkthroughs are saved in the `captures` folder and listed in History. Start one with the **Start Walkthrough** button in Quick Record; while it records, the recording overlay has **Snap** and **Done**, so no shortcut is needed. The shortcuts start unassigned (**Settings → Hotkeys → Walkthroughs**), and the tray menu has **Start Walkthrough** and **Take Screenshot**.
- **Watch a walkthrough take shape as you record it** — a column at the right edge of the screen shows your voice as rows of ticks, like lines of writing, and each screenshot drops in as you keep it. At **Done** the ticks close up into lines while the document is written, the header says its length and screenshot count, and the column fades once it is ready. It never takes focus and stays out of the screenshots, and you can drag it out of the way; the next walkthrough opens it at the edge again.
- **Drag the recording overlay out of the way** — the overlay still opens next to the pointer, but you can now drag it anywhere on the screen without taking focus from the app you're dictating into. It stays where you put it until the recording finishes, and the next one opens next to the pointer again.
- **Choose how walkthrough documents look** — **Settings → General → Walkthroughs** sets the title or leaves it out, and turns the date and length line, the note on how to read the document, and the screenshot captions on or off. The PDF's paper can be Letter or A4 instead of following your region. Your words and screenshots are always included.
- **The Start Walkthrough button says what it does** — hovering it shows its shortcut like the other recording buttons, and a **New** badge in its corner (a **?** after your first walkthrough) explains the feature.
- **Annotated screenshots on their own** — outside a walkthrough, **Screenshot** freezes the screen for the same markup and copies the result as a picture, a file and its path, so it pastes into chat apps, folders and terminals alike.

### Fixed
- **Host Mode serves more paired computers at once** — each computer holds a connection for dictation and another for history, and a meeting adds one, so twelve shared slots filled at about six computers. Connections that hadn't said who they were also took those slots. Paired computers now share 32 slots, and connections still saying hello have their own 12, so neither can crowd out the other.
- **Record uploads no longer hold up dictation on a shared host** — storing records used the same two work slots as transcription, so a computer backing up its history could make another computer's dictation wait or come back "busy". Records use the disk, not the speech engine, so they now go through without a work slot.
- **Remote timing no longer counts the host's queue as network time** — the time a request waited for a work slot on the host showed up as network delay. The host now reports its time from when the request arrived.
- **The host no longer keeps a lock for every record it has received** — locks for finished uploads now go away instead of piling up for as long as sharing stays on.

## [2.7.6] - 2026-10-18

### Changed
- **"Chat model" is now named for its job** — the model picker is called **Cleanup model** in AI cleanup and **Insights model** in AI insights, and descriptions say "language model". Nothing is chatted with, so the old name described the API, not what the model does.
- **Settings sidebar chapters stay where you put them** — opening one chapter no longer closes the others, so the row you clicked stays under the pointer. The chapter you're in carries the highlight, and a mark on its guide line shows the current page.

### Fixed
- **Settings opens quickly again the first time** — with a large runtime such as Qwen's installed, the first open after launch took about 4 seconds while it measured the runtime's files one by one. Sizes now come from the folder listing itself, so it takes about 1 second.
- **Numpad shortcuts work in other apps on Linux (X11)** — the default record shortcut, Num *, and Num − for cancel only worked while an OpenWhisper window had focus. The keyboard hook saw numpad * as the same key as Shift+8, so `kp *` never matched. Keypad keys now keep their numpad names, including with Ctrl or Alt held (such as Ctrl+Alt+Num *), and shortcuts set with the numpad save under the same names.

## [2.7.5] - 2026-10-16

### Added
- **Month and year picker in the History calendar** — click the month title or press **M** to jump to any month or year, with each one's recording count for the kinds you have filtered on.
- **Optional guided setup for new installs** — a brand-new install offers a short setup window once the main window is up. **Record** covers the microphone, the shortcut, and whether the speech model is downloaded yet. **Clean up** covers optional AI cleanup: where the text goes, and whether a key is needed. **Output** covers auto-paste, the clipboard and the live transcript. It ends on a page where you can try your shortcut right away. Each choice saves as you make it, through the same code as Settings, and setup never turns cleanup on or downloads anything by itself. **Not now** dismisses it for good; **File → Guided setup…** runs it again any time. Existing installs are never offered it.
- **Local inference server presets** — the text-model picker for AI cleanup and meetings now includes LM Studio, vLLM, llama.cpp and LocalAI next to Ollama, each preset to its server's standard local address (llama.cpp uses llama-server's new default port, 9931). **Edit** changes the address or sets an optional API key variable for servers started with one. **Custom…** adds any other OpenAI-compatible endpoint.
- **Local servers report their models** — the picker marks local servers that are running, tells LocalAI and llama.cpp apart on port 8080, and suggests a running local server when a cloud provider's key is missing. Each model's context window, tool support and thinking support come from the server itself, and embedding, speech and rerank models no longer appear in the chat model list.
- **Self-hosted servers are asked about their models before the first request** — the first dictation cleanup, fast judgment or meeting after launch reads the model's real context and thinking control from Ollama, LM Studio, vLLM, llama.cpp, LocalAI or a custom server on this computer, and meetings record it.
- **Thinking level for local thinking models** — Ollama, LM Studio, vLLM, llama.cpp and LocalAI models that can think now offer the Thinking level control, and Off turns thinking off where the server supports it.
- **API transcription with Groq or your own speech server** — dictation and uploads on the API engine can use Groq or an OpenAI-compatible speech server you run (Speaches, LocalAI, vLLM, whisper.cpp started with `--inference-path /v1/audio/transcriptions`, or a custom address) in place of OpenAI. A new **Server** field sits beside the model in the main window and on the Voice model page, and models are listed from the server. OpenAI stays the default with your saved model. Self-hosted servers get a 10-minute request limit for first-request model loads and CPU transcription.
- **Fast judgments on your own text model** — citation checks, live highlights, the questions radar, semantic history search, meeting voice commands, Route by voice and insight review can run on your AI insights or AI cleanup model. With a model on this computer they send nothing to a judging service, and live highlights, the questions radar, voice commands and semantic search work even in meetings with AI insights off (citation checks and insight review still work on AI insights' output). A hosted model, or one on another computer, still needs AI insights consent. Choose it under **Meeting Mode → Fast judgments → Judge**, where Test reports how long your model takes. On thinking models it asks for thinking off so the short answer isn't cut off, and a judgment that won't fit the context your server reports is skipped; Test says when the context is too small and how to raise it. Its probabilities are the model's own estimate, so the thresholds tuned on TypeSafe's model are a starting point rather than measured.
- **Security policy, contributor guides and network page** — [SECURITY.md](SECURITY.md) explains how to report a vulnerability privately and how Host Mode, the dashboard, MCP, automation, downloads and updates are protected. [Network and privacy](docs/network-and-privacy.md) lists every connection OpenWhisper can make and which are on by default. The repository also has a code of conduct, a pull request template and a feature request form, the bug report asks for the speech engine and text provider, and CONTRIBUTING explains pull requests and how to add a provider or engine.

### Changed
- **Settings opens on Home, with one sidebar** — the Basic and Advanced views are gone. **Home** shows where your words go, then the everyday settings as live controls (microphone, recording shortcut, voice model, AI cleanup and its level, auto-paste, the live transcript, dictionary, snippets and styles, meeting cleanup and reports, theme, font size and updates) and what is downloaded. Every card links to its full pages. The sidebar is Home plus six sections (Dictation, Personalize, Automate, Meeting Mode, Models & storage, App); only the open section lists its pages, each still showing its current value, so it fits without scrolling. Search moved to the header, and a window too narrow for the sidebar gets a page menu there instead. Links into any Settings page keep working, and opening Settings no longer reads the microphone list until you open Home's microphone menu.
- **Privacy wording names where audio and text go** — the API engine's tooltips, the Dictionary page, the Settings privacy summary and dictation rules say which server receives audio, and say it stays on this computer for a local server. The AI insights consent dialog says when Fast judgments also send excerpts elsewhere.
- **The meeting dashboard ships its own fonts** — DM Sans and Instrument Serif are bundled instead of loaded from Google Fonts each time the dashboard opens.
- **The meeting agent no longer identifies itself as Pi** — the Pi agent core runs with its install telemetry off, so its OpenRouter requests carry only OpenWhisper's attribution.
- **New releases are noticed while OpenWhisper runs** — the app asks GitHub for the latest release when it starts and every 4 hours after that, instead of only at launch and at most once a day. A newer release appears as an **Update to x.y.z** button in the title bar and in the tray menu, and both stay until you update, in place of a dialog at startup. **Later** in the update dialog no longer hides that release; **Don't notify me again** turns the notice off. Git checkouts no longer check on their own, but **Help → Check for Updates** still works there.
- **The update-check switch says what it contacts** — Settings explains that OpenWhisper asks GitHub's API for the latest release when it starts and every 4 hours while it runs, sending only the app version. The check is still on by default.
- **The final highlight pass checks the newest minutes first.**
- **The Backup page's calendar matches History's** — the same month grid, sliding months, keyboard moves and month picker. The latest backup is tinted green and planned backups get a dashed outline.

### Fixed
- **An update made while OpenWhisper runs asks for a restart** — when a pull or merge moves a source checkout to a new commit, or a package upgrade replaces an installed build, the running app now offers **Restart now** within a few seconds, waiting until no recording, meeting or transcription is in progress. Before, features loaded later mixed old and new code and failed with errors such as "cannot import name". A meeting that fails after such an update offers the restart too, with the original error under **Show Details**. **Don't show this again** mutes the prompt, and a switch under **Settings → Updates** and on Home turns it back on; a meeting that fails still offers the restart.
- **Help → About no longer collapses on tiling desktops** — only dialogs larger than the screen get a scroll area, so message boxes on Omarchy keep their size.
- **No dark strip on the Backup page** — the backup checkbox row and the Choose backup row no longer paint a dark band over their cards.
- **Local servers get requests they can serve** — LM Studio, vLLM, llama.cpp and LocalAI no longer receive a forced 16,384-token output limit (vLLM rejected it for models with a smaller context), and AI cleanup keeps temperature 0 on them, the same as a custom endpoint on the same server.
- **Every server you run gets the two-minute model-load timeout** — a custom endpoint on this computer now waits as long as the presets do for its first cleanup.
- **Meetings on a custom endpoint check that the model really calls tools** — including endpoints on this computer. The standard engine falls back to JSON answers, and Pi asks for a tool-capable model.
- **Rerunning a meeting whose text endpoint was deleted stays off OpenRouter** — reruns and reports now use your chosen meeting endpoint instead of falling back to OpenRouter.

## [2.7.4] - 2026-10-14

### Changed
- **OpenAI cleanup uses GPT-6 Luna** — the OpenAI picker default and saved cleanup assignments using `gpt-4o-mini` now resolve to `gpt-6-luna`. Thinking Off explicitly disables reasoning for Luna. Other saved model/provider choices and meeting assignments are preserved; cleanup remains opt-in and OpenRouter Free remains the fresh-install default.
- **Qwen3-ASR transcribes files much faster on NVIDIA GPUs** — Qwen now decodes several 30-second stretches of a file at once, as many as the GPU has free memory for (up to 16), instead of one at a time. On an RTX 2060 a 12-minute file took 18 s instead of 69 s with Qwen3-ASR 0.6B, and 44 s instead of 75 s with 1.7B, with the same accuracy. A batch that runs out of GPU memory is retried smaller; one that fails for any other reason is decoded a stretch at a time, as before. The GPU memory a batch used is given back when it finishes. Uploads and long dictations use it; live preview, meetings, the CPU, Apple Silicon and remote engines are unchanged.

### Fixed
- **Qwen3-ASR no longer invents text for silent stretches** — before decoding a stretch of audio, Qwen now checks it with the speech detector Local Whisper uses and skips it when nobody speaks. A call recording that began with 25 seconds of near-silence used to start with a sentence nobody said. Stretches with speech, however quiet, are decoded exactly as before, and the other engines are unchanged.
- **No double spaces where a recording had a pause** — transcripts from Parakeet, Nemotron, Moonshine and Qwen no longer get an extra space where a stretch of a file had no speech.

## [2.7.3] - 2026-10-11

### Added
- **Microphone-processing benchmark tools** — developer tools compare raw audio, conditioning, RNNoise, and AudioForge simulations with optional installed speech models. The source includes paired scoring, latency checks, regression tests, and the initial smoke results. These are experiments outside the app; dictation processing is unchanged.
- **Settings design proposals** — three mockups and their design notes explore compact essentials, unified sections, and optional guided setup.

### Fixed
- **Qwen3-ASR loads in the installed Windows app** — the speech worker now uses the downloaded runtime's packages before the app's bundled copies. The app's newer tokenizer was overriding Qwen's compatible version and stopping model loads on both CPU and GPU, even with the updated runtime installed.

## [2.7.2] - 2026-10-11

### Added
- **Actions: send what you say somewhere other than the cursor** — **Settings → Automate → Actions** turns a shortcut into "record, then do this with my words": open a new Claude Desktop or ChatGPT chat with them ready to send, send them to a running Claude Code session, POST them to a webhook (signed), run a program with them on its input, copy them, or just tell your scripts. Words can be sent raw, cleaned up, with a cleanup profile, or rewritten by a transform first, and an answer (from a webhook, a program or an agent) can be pasted into the app you started in, shown in the Scratchpad or a notice, or copied. If an action fails, or its formatting can't run, your words still go through or are copied, and the notice says why; **Cancel** with nothing recording, or once your words have gone to the action, stops actions that are still running. Each run is saved in History as `Action · <name>`. See [Actions, live events and hooks](docs/automation.md).
- **Agent hotkey** — the Actions page finds Claude Code, Codex or OpenCode on this computer and sets up one shortcut that opens a session with your words (in the agent's app when it's set up, otherwise a new terminal) or asks it for a quick answer with no tools or files, shown in the Scratchpad. It can include your selected text and the app's name, and start in a working folder.
- **Route by voice** — say an action's name first ("Claude, what rhymes with orange", "todo: buy milk") with the new **Route by voice** shortcut, or optionally at the start of any dictation, and the words go to that action; anything else is pasted as usual. Fast judgments (TypeSafe's Jev, through TypeSafe or OpenRouter) decides in about a tenth of a second and gives up after 1.5 s, and the notice says when it couldn't decide. On 146 test sentences it routed none by mistake. Only words that start with an action's name, or were recorded with Route by voice, are sent, with each action's name and description — never its link, address, program or folder.
- **Live events, webhooks, programs and text filters** — OpenWhisper publishes what it does (recordings, finished dictations, saved history, actions, meetings) as events. **Settings → Automate → Hooks** sends chosen events to a webhook (Standard Webhooks signatures, retries, no redirects, a test button and recent deliveries) or runs a program with each event as JSON on its input, and lets a web address or program change dictated words before or after AI cleanup within a short time limit, keeping your words if it's slow or fails.
- **A local live API** — on the same listener and token as MCP (**Settings → Automate → API & MCP**), programs can follow events as a Server-Sent Events stream with resume, list and run actions, start, stop and cancel recordings, register text filters and show notices. Running actions, starting recordings, changing text and sending words to your coding agents each need their own switch, all off by default; following events is on, like reading history, and never includes text you had selected. Actions and recordings a program starts never read the text near your cursor or your selection, and a program's words, or words its text filter changed, reach your coding agents only with that switch. Deleting history also removes it from the event replay.
- **More for agents over MCP, and MCP Events** — connected agents can see whether OpenWhisper is recording, list your actions, read recent events and, only with your permission, run actions, start dictation and show notices. **MCP Events** (preview, off by default) lets an agent subscribe to events and receive them as signed webhooks after a verification challenge.
- **Claude Code channel (research preview)** — `OpenWhisper --channel` lets a running Claude Code session receive what you dictate with a "Tell my Claude Code session" action, and answer near your pointer. Claude Code is told which messages you dictated and which another program sent. **API & MCP** shows the `.mcp.json` entry and the command to start Claude Code with it.

### Changed
- **Agents can no longer read or change the custom AI cleanup prompt over MCP** — it is free-form instructions for the model that prepares your words, including words that actions send to your coding agents, so an agent allowed to edit it could steer them. Other settings agents can change are unaffected; a permission you gave for the prompt before is ignored.
- **MCP moved to Settings → Automate → API & MCP**, next to Actions and Hooks. Restoring a backup now also switches off webhooks, programs, text filters, actions that run something, the live API's action permissions and MCP Events.

### Fixed
- **Remote engines appear when OpenWhisper opens from Finder or the Dock on macOS** — Tailscale's app executable could start its GUI instead of returning the device list, leaving the search limited to the local network. OpenWhisper now explicitly requests Tailscale's command-line mode for discovery and pairing identity checks.
- **Cancel says what really happened** — pressing Cancel with nothing to cancel now says "Nothing to cancel" instead of "Canceled", pressing it twice no longer reports the cancel twice, and a Cancel that lands just as an upload finishes now cancels it (a multi-file upload keeps the files already transcribed and says so).
- **Coding agents don't get OpenWhisper's old API keys after you change `.env`** — a key you changed or removed in OpenWhisper's `.env` while it ran still reached the coding agents it started for Meeting Mode. OpenWhisper now remembers which keys it loaded and keeps all of them from the programs it starts, including keys an editor such as VS Code had already loaded from the same file. A line in `.env` that no environment can hold is skipped instead of stopping the rest from loading.

## [2.7.1] - 2026-10-11

### Added
- **Choose whether the clipboard comes back after a paste** — **Settings → General → Output** has a new **Restore the clipboard after pasting** switch. It's on by default, which is how pasting already worked: what you had copied is put back once the transcript lands. Turn it off to keep the pasted text on the clipboard so you can paste it again. It covers dictation and Command Mode rewrites, and with it off OpenWhisper no longer copies your clipboard while you speak.

### Changed
- **Parakeet is the default on Linux x86_64** — new Linux x86_64 installs start on Parakeet instead of Local Whisper, as Windows x64 already does. On 60 English clips it made about 40% fewer word errors than the Whisper defaults, and finished 5.8 times sooner on a GTX 1050 Ti and 8 times sooner on an RTX 2060. On a CPU, short dictation came back sooner but long recordings took longer, and the model is a 714 MB download versus 148 MB for Whisper base. Existing installs keep the engine they use, including ones that never chose one, and Linux ARM stays on Local Whisper. Parakeet covers 25 European languages; for others, choose Local Whisper in **Settings → Voice model**. Details are in [the benchmark](docs/linux-asr-default-2026-10-09.md).
- **Parakeet and Nemotron offer your NVIDIA GPU on first use** — when either is on Auto and no speech runtime is installed yet, the runtime prompt now offers NVIDIA Speech GPU for a card that can run it (CUDA on Turing and newer, or Vulkan on older cards on Linux), with NVIDIA Speech CPU as the alternative. It used to offer only the CPU runtime, so these engines ran on the CPU until you installed the GPU runtime from **Settings → Downloads**. The prompt names the card and both downloads' sizes, and installing either runtime settles it. A device set to CPU or CUDA keeps its own runtime.
- **One place for how OpenWhisper looks** — **Settings → App → Appearance** now holds the theme, the window font size, the recording overlay's look (with its live preview and label switches), and the live preview's text size. They used to be split between General and Recording. In Basic settings, the App tab links to it.

### Fixed
- **Update checks keep working when GitHub's API is rate-limited** — OpenWhisper now checks GitHub's regular release page and checksum file when the API quota is exhausted. Verified downloads remain available, and the checker remembers GitHub's retry time. Failed checks also wait an hour before another automatic attempt.
- **A crash at startup on Windows when WMI is unhealthy** — OpenWhisper asked Windows Management Instrumentation (WMI) for the CPU type while loading its settings, and when the WMI service was failing, the app could close before its window appeared. It now gets the CPU type from Windows directly and asks only where the answer matters.
- **Turning sharing off tells a waiting computer why** — a computer waiting for you to allow its pairing request sometimes heard only "The host closed the connection before answering." Now the host waits up to two seconds for the request to say it stopped sharing before closing connections.
- **No keyring password prompts on Linux when no key is saved** — on a desktop with no "Default" keyring yet (common outside GNOME), every launch, and every Start or Stop Recording, asked to "Choose password for new keyring", even with no API key ever saved, and startup could take 80 seconds or more while the prompts came and went. Looking up a key no longer creates a keyring; only saving one does. If you decline to unlock a keyring that holds a saved key, OpenWhisper doesn't ask again until you save or remove that key in Settings.
- **Files that can't be transcribed say why in plain words** — an empty, damaged or non-audio file now shows its name and one sentence ("This file is empty.", "This doesn't look like an audio file.") instead of FFmpeg's errno text cut off at the edges of the drop zone. Dropping only non-audio files says which formats work instead of doing nothing.
- **The Upload tab clears the last result when new files come in** — adding or removing files, or starting the next job, now clears the previous transcript and its "Transcribed in…" line, so they can't be mistaken for, or copied as, the new file's result. History still keeps every transcript.
- **Errors stay out of the transcript** — when a recording or upload fails, for example because the speech model isn't downloaded yet, the reason shows on the status line and on the Upload card instead of in the transcript box, where Copy would have copied it.
- **Model download failures say what to do** — a download that fails offline or on a full disk now reads, for example, "Couldn't reach the download server for 'base'. Check the internet connection, then retry in Downloads." or "Not enough disk space for 'base' (about 145 MB).", with a link to Downloads, instead of a raw errno. A failed background update check no longer replaces that message two seconds later.
- **Updates behind HTTPS-inspecting security software say what to do** — when network security software that inspects HTTPS traffic replaced GitHub's certificate, the update check and the update download showed a raw "Could not reach the update server ([SSL: CERTIFICATE_VERIFY_FAILED] …)". They now explain the likely cause and name the hosts to ask IT to allow: api.github.com, github.com and release-assets.githubusercontent.com.
- **A stopped speech engine shows one line, not a traceback** — when the speech worker exits unexpectedly, the status line says so and points to openwhisper.log, which now holds the worker's full output.
- **Quitting during work asks first** — Quit from the button, the menu or the tray during a recording, a transcription, a meeting or a component install now asks before stopping it.
- **Upload transcripts no longer run under the reading-window button** in the pane's corner.
- **Meeting Mode on Linux starts with one short notice** — opening Meeting Mode on Linux the first time showed a full-page warning with three required checkboxes, then a welcome dialog. Now one notice says what the preview does, with **Try the preview** and **Not now**. The Meeting Mode tab also looks selected once it's open, instead of greyed out like a disabled tab.
- **Linux system-audio setup buttons are readable** — **Continue microphone only** was cut to "ontinue microphone onl" at the default window size. The buttons now sit in two rows that wrap instead of clipping, **Continue microphone only** is the highlighted default, the explanation scrolls on short screens while the buttons stay in view, and the "no audio server" case keeps its diagnostic commands behind **Show diagnostic commands**.
- **Packaged Linux installs get reinstall advice, not pip** — when the bundled audio component is missing from a .deb or pacman install, Meeting Mode now says to reinstall OpenWhisper (with the exact `apt` or `pacman` command) instead of suggesting `pip install`, which can't help there.
- **Dashboard cards no longer cover the live transcript** — in a browser window 640 to 1200 pixels wide, the **Top insights**, **Captured** and **In the room** cards painted over transcript lines. They now stack below the transcript.
- **Ending a meeting shows "Ending" right away** — after you confirm **End** in the dashboard, the header switches to Ending at once instead of looking unchanged for up to 20 seconds while capture winds down. An End request that takes over a second is now logged with where the time went.
- **Enter no longer starts a big download** — the model download prompt made **Download once** its default button, so one stray Enter started, say, the 3.1 GB large-v3 download. **Cancel** is now the default, and the size is in the title (`Download "large-v3" (about 3.1 GB)?`) instead of below the fold; the rest of the notice scrolls on short screens. The speech-runtime prompts default to **Later** the same way. Each model in the main window's Model menu shows its download size as a tooltip.
- **`openwhisper --help` prints usage** instead of opening the app. From a source checkout, `--help`, `--version`, `--diagnostics`, `--api`, `--self-test` and `--workflow-smoke` now answer in the terminal instead of in the background.
- **Settings opens wholly on screen** — on a small screen such as 1024×640, Settings opened off the right edge and over the main window's footer. When it doesn't fit where it would open, it's now centred on the screen. The **Done** button's tooltip mentions Esc.
- **History's count matches its list** — the History header could count fewer entries than the cards shown. The count now comes from the cards themselves, and an entry can no longer get two cards.
- **Remove doesn't appear under the click that finished an install** — in **Settings → Downloads → Components**, Remove takes the place of Install, right under the pointer, so it now ignores clicks for a moment after an install finishes. **Download selected** looks disabled when nothing is ticked and says why, and every disabled highlighted button now looks disabled.
- **Idle Stop and Cancel no longer look pressable** — Quick Record's Stop and Cancel showed tinted red and orange fills while nothing was recording. They're plain outlines until a recording starts. A finished result's timing line also scrolls into view instead of hiding behind the footer on short screens.
- **A possible crash when Settings closed during the coding-agent scan** — the Meeting Intelligence agent scan ran on a thread that held onto the Settings page. If the page closed before the scan finished, the thread could delete or signal a widget that was gone, which crashed the process (seen in a Linux test run). Scan results now reach the page through an object that lives for the whole session.
- **Meeting reports show bold and italic text instead of asterisks** — notes, decisions, actions, risks and timeline beats written as `**400 beta users**` showed the asterisks in the Ribbon, Brief, Signal, Editorial and Handoff reports, the History preview and the Room display. They now render the way the live dashboard panes already did. Questions, transcript quotes and the Handoff recap email stay plain text. The custom report hint no longer calls the writer a "cloud" model, since reports use whichever model runs the meeting's AI insights, local or not.
- **Remove and other main buttons show their colour again** — the **Remove** buttons for paired computers in **Settings → Remote engine → Share this computer** and **Remove saved key** in **Settings → API keys** were grey with blue text instead of red, and the main button of the update, model download, meeting consent, meeting recovery, system audio, host models and text endpoint dialogs was grey instead of blue. A disabled red button, such as **Remove saved key** with no key saved, now looks disabled instead of clickable.

## [2.7.0] - 2026-10-09

### Added
- **Run fast judgments on your OpenRouter key** — **Meeting Mode → Fast judgments** has a new **Jev connection** switch: *TypeSafe* (direct, with a TypeSafe key, as before) or *OpenRouter* (the same Jev 1.13 model through OpenRouter, billed to your OpenRouter credits, no TypeSafe account needed). Every fast-judgment feature follows it: topic changes, spoken instructions, highlight pulses, the questions radar, citation checks, semantic history search and the end-of-meeting insight review. **Test** sends one tiny judgment over the chosen connection and reports the speed, a rejected key, or an OpenRouter account out of credits. When the chosen connection has no key but the other one does, the warning offers to switch in one click. Switching mid-meeting applies to the next judgment. The page and the sidebar say which service receives excerpts, and nothing switches on its own: TypeSafe stays selected until you choose OpenRouter.
- **Knows which app you're dictating into** — OpenWhisper notices the app you dictate into (and, in a browser, sites like Gmail, Slack or Notion) using the operating system's own window information on Windows, macOS, Hyprland and X11. It stays on this computer and is used for styles, terminal safety, History and Stats. Turn it off under **Settings → Personalize → Styles**.
- **Read text near the cursor (Windows, opt-in)** — dictation continues your sentence with the right spacing and capitals, and spells names the way they're already written nearby. The text goes only to your AI cleanup provider with that dictation and is never saved. Password fields, terminals, OpenWhisper's own windows and apps on **Never read from** are never read.
- **Styles for each kind of app** — **Settings → Personalize → Styles** sets a tone for Email, Work messages, Personal messages and Other (Formal, Casual or Very casual), with live examples and your own app choices. Styles apply while AI cleanup is on; existing setups stay Formal everywhere, which is today's output. Terminals never get line breaks and code editors keep identifiers exactly as written.
- **Cleanup levels** — **Settings → AI cleanup → Cleanup level** offers Light (punctuation and fillers), Medium (also spoken corrections, lists and paragraphs) and High (also tighter wording). The AI cleanup switch stays the on/off control, and Basic → Dictation has the same choice. A saved custom prompt shows as **Custom**, and choosing a level asks before removing it.
- **Spoken corrections and lists** — at Medium and High, "meet at 2, actually 3" becomes "meet at 3" while an ordinary "actually" stays, and "first… second…" becomes a list (kept inline in terminals and in apps OpenWhisper can't identify). Cleanup profiles handle corrections too.
- **Command Mode** — select text, use your Command Mode shortcut and say how to change it ("make this more concise"), and the rewrite replaces the selection. With nothing selected, say what to write and it's typed at the cursor. It follows push-and-hold or toggle and uses your AI cleanup model even with cleanup off. It never sends a copy shortcut to a terminal, never reads apps on **Never read from** or password fields, and pastes only when it can confirm the app hasn't changed (otherwise the result is copied). The outcome, or the reason nothing changed, shows briefly near the pointer. A rewrite waits up to 30 seconds for the model (a minute for long text) and suggests a faster model when it runs out. Results are saved to History with the original. Set the shortcut on **Settings → Personalize → Commands**.
- **Transforms** — saved rewrites (Polish, Make concise, Fix grammar, Prompt engineer, or your own) with optional shortcuts that rewrite the selected text in any app, and from the Scratchpad.
- **Personal dictionary** — **Settings → Personalize → Dictionary** keeps names and terms OpenWhisper should always spell your way; star the ones that matter most. Add what a word "sounds like" and it's fixed in every transcript, even with AI cleanup off. Local Whisper (hotwords), the OpenAI API (keywords or prompt) and remote hosts running Whisper listen for your words directly, and the page says per engine whether the speech model hears them. Spelling-only Learned rules can be moved there in one click.
- **Learns from your corrections** — with **Read text near the cursor** on, fixing the same dictated word twice adds it as a **Learned** word with a **New** badge, which you can keep or undo. Changing a word back after AI cleanup changed it counts the first time: the word is added with a **Kept as said** badge, and AI cleanup is told never to replace or respell it.
- **Snippets** — **Settings → Personalize → Snippets**: say a trigger phrase ("my calendar link") to insert saved text exactly, with no AI. Said on its own, AI cleanup is skipped; said inside a sentence, the text is protected during cleanup and inserted afterwards. **Keep formatting** pastes light Markdown (bold, italic, links, lists) as rich text where the app supports it.
- **Hands-free recording** — in push-and-hold mode, double-tap the record hotkey to keep recording, then press it again to stop. A single quick tap still cancels. The overlay shows a lock while hands-free. Turn it off with **Double-tap to keep recording** in Settings → Hotkeys.
- **Mouse side buttons as shortcuts** — Mouse 4 and Mouse 5 (with or without modifiers) can be any shortcut on Windows and X11. On Windows the bound button stops working as Back/Forward in other apps; X11 warns that a bare side button still reaches the app.
- **Ranked microphones** — **Settings → Recording** takes a preferred microphone and an ordered list of backups, with System default always last. If the microphone is unplugged mid-dictation, OpenWhisper continues on the next one in the same recording and the overlay says so. Microphones are remembered by name instead of a number that shifts between launches (your existing choice carries over), each is listed once, and **Refresh** finds microphones plugged in after launch. Meeting Mode uses the same order.
- **Dictate in several languages** — pick **Languages I dictate in** on **Settings → Voice model**, then switch from a chip on the dictation overlay, the tray's **Language** menu, a shortcut, or the Omarchy bar. A switch applies to the dictation in progress and never reloads the engine.
- **Scratchpad** — a floating notepad (**View → Scratchpad**, the tray, a shortcut, or the Omarchy bar) that stays on top. Dictation goes straight into it while it's focused, and notes save automatically and are included in backups. Copy all, Clear with undo, and Transforms.
- **Stats** — **View → Stats** and the tray open your words this week and all time, words per minute, words AI cleanup changed, your day streak, top apps and the last 14 days. Stats stay on this computer and survive Clear history; **Reset stats** starts over.
- **Undo AI edit** — a History entry toggles between **Original** and **AI**, and **Use this version** makes the one on screen the version History, search and exports show. Cards offer **Undo AI edit** / **Use AI version**, and edits also update the copy on a paired host. An optional **Paste original of last dictation** shortcut pastes your last dictation as you said it; the tray's **Copy original of last dictation** copies it.
- **Play recordings in History** — Play/Stop with a progress line on History cards and in the entry dialog; recordings kept on the host are fetched first.
- **History shows the app and cleanup level** — cards show the app you dictated into, the cleanup level and model, and a **Command** / **Transform** label for rewrites. Search also finds entries by app.
- **Personalize section** — Dictionary, Snippets, Styles, Learned rules, Profiles and Commands sit together in Settings, and Basic → Dictation gets a Personalize group. A one-time "New in OpenWhisper" note points to them. See [Personalize dictation](docs/personalize.md).
- **Remote engine vocabulary** — hosts advertise `recognition_hints`, so a paired client's dictionary steers a Whisper host. Older hosts and clients keep working (protocol version 1).
- **MCP** — agents can read and set the cleanup level (its own permission).
- **Recording overlay looks** — **Settings → Recording → Overlay** picks how the dictation overlay draws your voice: Ribbon, Bars, Mirror wave, Aurora, Pulse, Dots, Bait ball, Real fish, Deep-sea glow, Fizz, or Classic (the original particles), with a live preview. Switches hide the pulsing dot, the "Recording" label or the clock. Each look has its own Processing and Transcribing, a finished result fades out instead of vanishing, and toggles, copies, finished commands and cancels play short animations. MCP agents can read and set the look.
- **Jump to any month in the backup calendar** — clicking the month title on **Settings → Backup & restore** opens a month picker, and clicking the year opens a decade of years, so dates months or years away are a click or two instead of one month at a time. **Esc** returns to the days without changing the month, and **Today** comes back to the current date.
- **History calendar** — **View → History Calendar** (Ctrl+Shift+D), or the calendar button in the History and Past Meetings headers, lays out dictations, transcribed files and meetings on a month calendar. Days glow brighter the more was recorded and list their recordings in each kind's color; pick a day to see its recordings with time, length and where each is kept, then open or copy one. The Dictations, Files and Meetings chips filter the month, a strip of the past year jumps to any month, and the header shows the month's totals, busiest day and your day streak. Arrow keys move between days, Page Up/Down change the month and T returns to today. Older local-time and newer UTC entries land on the same local day.

### Changed
- **Qwen3-ASR runtime on PyTorch 2.7.1 with CUDA 12.8** — the Windows runtime now runs on GTX 10 series through RTX 50 series cards. The previous PyTorch 2.6 build (CUDA 12.4) has no code for RTX 50-series GPUs, so Qwen3-ASR failed there. An installed runtime shows **Update available** in **Settings → Downloads**; the update is a 3.5 GB download.
- **History card's Copy Fixed is now Copy** — it copies whichever version (original or AI) the entry shows.
- **Shortcut conflicts are refused** — Settings refuses a shortcut that another action, profile or transform already uses, and says which one.
- **Optional hardware testing** — manual hardware checks remain useful guidance, but release uploads no longer require a hardware report. Automated source, installer, provenance, and checksum checks remain required.

### Fixed
- **Canceling a shortcut capture on Windows** no longer switches off every global shortcut until the next rehook.
- **Shortcuts captured with the Windows key** now work.
- **Held shortcuts on Windows** no longer repeat their action while held.
- **A fast second press of the same shortcut on macOS and Linux** is no longer dropped as a duplicate.
- **Clicking the dictation overlay** no longer takes focus from the app you're dictating into.
- **Starting to dictate right after a short overlay notice** no longer hides the overlay mid-recording.
- **Pressing Enter in a Settings field** (adding a Learned rule, saving an API key) no longer switches Settings to the Basic view.
- **Push-and-hold on Windows with a Shift+digit or Shift+symbol shortcut** now stops when you let go of Shift first, instead of leaving the recording running.
- **A push-and-hold recording that spans the five-minute hotkey refresh** now stops when you let go: the refresh waits until the held key is up, and a release lost some other way is recovered by pressing and releasing the key again.
- **Settings in narrow windows with large text on Linux** — the Hotkeys, Backup, Commands, Snippets, Dictionary and Voice model pages keep their buttons inside the window: rows stack once their buttons no longer fit side by side, measured in the font in use rather than at fixed widths.
- **The Command Mode shortcut field in a narrow window** no longer draws its box over the Clear button (seen with macOS fonts).
- **Meetings with OpenCode no longer leave sessions in your OpenCode history** when the meeting ends right after a pass; closing now waits briefly for their deletion.
- **Meeting agent checks on macOS** no longer fail with "Operation not permitted" while cleaning up a check that timed out.
- **Qwen3-ASR on a GPU its runtime can't use** — on Auto it now loads on the CPU and says why; with CUDA chosen it names the card and suggests updating the runtime or using the CPU, instead of failing with "no kernel image is available". Optional speech engines that fail to load now write the reason, with the engine's own error output, to the log.
- **Omarchy/Hyprland auto-paste** uses Ctrl+Shift+V in more terminals (GNOME Terminal, Ptyxis, MATE Terminal, Tabby and others).
- **Holding the enable/disable shortcut on Windows** (Ctrl+Alt+Num* by default) no longer turns dictation on and off repeatedly, or starts a recording when Ctrl+Alt are let go first.
- **Transcribing a host-kept History entry again** no longer risks using a partly downloaded recording; a download that drops midway is fetched again.
- **Settings opens without a stray scroll bar** — the window opens slightly taller, so Overview and General fit without scrolling at 115% text size.
- **Sidebar selection outline no longer hidden by its scroll bar** — sidebar rows were sized for a wider sidebar when Settings opened, and after the sidebar was narrowed, so the scroll bar covered the right edge of the selected page's outline until the sidebar was widened.
- **Quieter logs during meetings** — microphone and loopback discovery log an outage when it starts and again when it recovers, not on every one-second probe; an out-of-date Pi meeting agent is reported once per version; and a browser tab or MCP client that drops its connection no longer logs a Windows connection-reset traceback. A meeting engine that hangs at shutdown now logs where it was stuck.
- **A brief audio hiccup no longer ends a dictation** — when the computer falls behind the microphone for a moment (most often just as recording starts with Live preview on), the recording now carries on past the short gap instead of stopping with "Audio input overflow or device error". Only hiccups that keep coming within a few seconds still stop the recording.

## [2.6.15] - 2026-10-05

### Added
- **Meeting audio check and focused corrections** — the meeting dashboard shows capture health and offers an Audio Check. Transcript corrections can target selected text without replacing the rest of the segment.
- **Pair with a computer on your network without Tailscale** — **Settings → Remote engine → Use another computer** now lists the computers on your network that share their engine, together with your tailnet's, and **Connect** asks the host. The host's owner sees the request with a six-digit number that this computer shows too, and pairs it by clicking **Allow** if the numbers match. Nothing to type, and nothing in the middle can make the numbers match. Your own Tailscale computers still pair at once. **Check every address** finds hosts that a router hides from the search, and **Enter an address** keeps the code for older versions. Turning on sharing with nothing paired has a code ready.
- **A paired host is followed when its address changes** — when the router gives the host a new address, or it changes its port, the client finds it on the network by its certificate, connects, and saves where it is now. The certificate is checked before anything is sent, as always.
- **Why other computers can't connect** — the sharing side says when Windows treats the network as public (with a button to its network settings), when a VPN may block the local network, and when the computer can't be found by searching. A computer that answered the search but refused the connection is reported as a probable firewall block on the host. A pairing that only works on your home network suggests Tailscale for using it away from home.
- **Rename paired computers** — **Rename** next to each computer under *Share this computer* changes the name it goes by on this host: in the list, on the host dashboard, and on the History and Past meetings entries it stored here, including ones already saved. A computer that is connected goes by the new name at once. **Rename host** under *Use another computer* does the same for the host, without reconnecting. Each computer keeps its own names and nothing is sent to the other; the name it paired with is shown beside the new one, and leaving the name empty goes back to it.
- **Manage your host's MCP from Settings** — a computer paired with a host gets a *This computer / host* switch on the MCP page, with the same controls for the host: turn MCP on or off, Tailscale access, agent permissions, and the address, setup prompt and access token for connecting an assistant to it. It opens on the host when only the host's MCP is running. The host's owner must turn on **Allow paired computers to manage MCP** under Settings → Remote engine (off by default, rechecked on every request, and cleared when a backup is restored). The MCP page is also more compact, with a status header that shows running and error states.
- **Basic and Advanced settings** — everyday controls live in compact Dictation, Meetings, and App tabs. Advanced retains the complete settings sidebar, model configuration, and search. Both views save the same settings, remember the selected view, and preserve links to detailed pages.
- **Local backup and restore** — a dedicated page in Settings saves settings, history, meetings, and optional recordings to a verified `.owbackup` archive. Restore previews the archive, applies it during a clean restart, and retains the previous data for recovery. Optional daily or weekly backups run while the app is open and idle, with configurable retention.

### Fixed
- **Engine changes during pairing handshakes** — a newly connected client is registered before its ready reply, so an engine change during connection setup cannot leave it on an obsolete model.
- **Busy remote hosts** — a host that refuses and closes a connection before the client sends its greeting still supplies a retryable busy response and its retry delay.
- **Model profile cut off in Downloads** — at larger font scales the Hugging Face, Original, and License buttons in a model's profile were squeezed into one row and painted over each other; they now wrap, with the main link on top. A long value such as a version hash or a custom model's folder path made every line of the profile wrap too wide and be cut off at the scroll bar; long values now wrap inside the visible width, and copying one still gives the original text.
- **Incomplete recordings** — capture drops, storage failures, and unfinished audio writes now remain visible as failures. Quick Record keeps recoverable audio without sending a partial result as a successful transcription; meetings retain an incomplete-audio warning.
- **Recovery scans** — a failed meeting recovery scan shows an error with a Retry action instead of appearing to find no interrupted meetings.
- **Meeting transcription under load** — the live queue has a fixed memory limit, with excess work retained in SQLite and audio files. Transient errors retry with a delay, while missing audio and exhausted retries remain available for an explicit recovery attempt.
- **Late meeting transcripts** — insights and notes track committed segments with separate durable cursors, so delayed audio remains eligible for processing after newer speech or an application restart.

### Changed
- **Settings polish** — every on/off setting is now a switch instead of a square checkbox, section headings are sentence case, and secondary buttons are compact and outlined. **Remote engine** is split into *Use another computer* and *Share this computer* tabs that show who is paired and whether sharing is on. **Downloads** has *Speech models* and *Components* tabs, with install and update counts in the titles, so components are no longer six screens down the model list. Cleanup, Hotkeys, Backup, API keys, Learned rules, Fast judgments, and After the meeting drop repeated headings and long descriptions. The **MCP** page keeps its two-column layout at the largest font scale.
- **Shared speech host capacity** — concurrent connections and costly requests have fixed limits. Overloaded hosts return a retryable busy response, and queued work has a bounded wait.
- **History sharing in MCP settings** — the permission to share this computer's history through its paired host's MCP now lives on the MCP page and stays available on either computer's tab. Existing preferences are preserved, and this permission remains separate from remote MCP administration and record storage.
- **Release qualification** — native candidates require the full source CI suite at the same commit. Packaged checks cover interrupted recording recovery and backup restore; uploading a candidate to a draft release requires hardware test evidence tied to its exact artifact checksums. See [Release health](docs/release-health.md).

## [2.6.14] - 2026-10-03

### Added
- **Meeting agents on macOS** — install Pi and the OpenCode SDK from **Downloads → Components** on Apple Silicon Macs, and on Intel Macs running from source, so the default Pi meeting engine works on a fresh Mac install.
- **Speech engines on Apple Silicon** — Qwen3-ASR (Apple GPU through PyTorch MPS, or CPU) and Moonshine (CPU, macOS 15+) runtimes, and the **NVIDIA Speech GPU (Metal)** runtime that runs Parakeet and Nemotron on the Apple GPU. Intel Macs running from source get NVIDIA Speech CPU.
- **In-place Mac updates** — **Help → Check for Updates** installs the verified release and restarts, keeping the previous version until the new one starts and restoring it otherwise. Copies that cannot replace themselves still open the verified DMG.
- **Notarized Mac builds** — the macOS build signs with a Developer ID under the hardened runtime and notarizes and staples the app and DMG when signing credentials are configured. Builds without them stay ad-hoc signed.

### Fixed
- **Packaged startup** — include lazy Qt widget modules in native builds and check their imports in the frozen self-test, resolving startup failures such as missing `ui_qt.widgets.tabbed_content`.
- **Linux system audio** — report loopback capture ready after the first block reaches its callback, so an immediate stop cannot discard that block.

## [2.6.13] - 2026-10-03

### Added
- **Installed meeting agents** — choose Claude Code, Codex, or OpenCode already installed and signed in on your computer. Each uses the shared meeting tools for live insights, notes, transcript polish, finalization, saved-meeting retries, and custom reports. Pi remains the default; the packaged OpenCode SDK remains available.

### Fixed
- **Meeting notes** — minutes can repeat facts from the other insight cards while duplicate note blocks are still rejected.
- **Installed Codex tools** — meeting passes disable unrelated user MCP servers before adding the meeting tools.
- **Agent cleanup** — installed agents and short probes retain ownership of helper processes even after the parent exits.

### Changed
- **Agent-only meeting intelligence** — label the native choice **Pi** with a π mark instead of OpenWhisper's name and app icon, and retire Standard API as a meeting-agent backend. Old `direct` selections resolve to Pi; missing Pi components no longer silently fall back to a homegrown API loop. Install/update the agent or choose another; recording still works without AI insights.
- **OpenAI text generation** — supported GPT-4o and GPT-4.1 models now use Responses across cleanup, meeting insights, custom reports, and the benchmark judge. Custom text endpoints can select Chat Completions or Responses, and saved meetings retain their endpoint choice.
- **Faster desktop and meeting dashboard** — load secondary views and Settings pages when opened, reuse unchanged history cards, page long meeting transcripts, and avoid loading full transcript collections for history summaries. Meeting capture starts before optional processors finish loading; queued audio is replayed when they are ready.
- **Lighter meeting updates** — copy only the state sections changed by an operation, reduce repeated settings reads, and advance the waveform using elapsed time. These changes preserve saved state and update ordering.

## [2.6.12] - 2026-10-02

### Added
- **Orukeet TDT 0.6B** — optional native Q8 weights from Oruk AI, a 25-language Parakeet adaptation, with CC BY-SA 4.0 attribution and weight-license details.
- **Experimental Parakeet MLX** — separate pinned MLX weights and runtime for Apple Silicon Macs, with Auto targeting the Apple GPU through Metal and a CPU option. Language is detected automatically. Actual Apple Silicon transcription validation is pending.
- **Supported language presets** — optional local engines and paired hosts offer Russian, Spanish, French, Portuguese, and Mandarin alongside English and Auto where supported. Moonshine stays English-only; Parakeet omits Mandarin. Qwen language names and Nemotron Mandarin prompts are passed correctly to their pinned runtimes.
- **Custom Whisper models** — add local model folders or discover compatible root and subfolder models in Hugging Face repositories and the local cache. Review discovered models before adding them, then assign them to dictation or meetings. Downloads and offline loading use the selected subfolder; removing a custom entry retains its files.
- **Direct client history queries over MCP** — clients can allow their paired host to search saved history and read transcripts and meeting insights while they are online. Agents opt in with `include_clients`, route reads by device, and receive explicit offline/disabled status. The shared desktop and Omarchy setting is independent of storage; Both retains host copies for offline access.
- **Copy MCP access token in Host mode** — the main desktop and Omarchy host dashboards now copy the running server's access token directly, with brief confirmation. MCP connection actions stack in narrow windows so all controls remain accessible.
- **Optional MCP controls** — agents can retitle local transcriptions and finished meetings, and read or change supported preferences. Retitling and settings access require separate permissions, with individual controls for writable preferences; all new permissions are off by default.

### Changed
- **Model download details and trust** — downloads and model details show sources, licenses, versions, and the limits of integrity verification. Custom model and speech-runtime dialogs explain their trust requirements. Built-in Whisper downloads and offline loads use pinned revisions.
- **Custom model hardware profiles** — GPU and architecture estimates recognize custom and fine-tuned Whisper sources while preserving distilled model profiles.

### Fixed
- **MCP startup** — enabling MCP now opens the system credential store correctly. Startup previously failed before opening history and showed a misleading history-database error.
- **MCP setup across computers** — optional Tailscale access provides a reachable host URL while keeping localhost available. Settings distinguishes the agent's computer, and Host mode copies the Tailscale setup when enabled. Local prompts identify their originating computer and no longer direct agents to enable an unrelated local OpenWhisper instance.
- **Meeting titles** — renaming a saved meeting keeps its database title, saved state, open dashboards, and MCP results consistent, including multiple dashboards open at once.
- **Meeting retries** — post-meeting steps retain their ownership until results are published and ignore progress from stale attempts, preventing overlapping retries and outdated progress.
- **OpenAI reasoning models** — cleanup and meeting insights use the Responses API for supported reasoning models. Saved meeting routes are migrated from stale protocol choices.
- **Pairing and history pagination** — paired services share the same device registry, and offline transcript segment cursors retain the correct source and filters.
- **MCP theme preferences** — settings correctly report inherited theme choices and restore them when an agent resets the preference.

## [2.6.11] - 2026-09-29

### Added
- **Omarchy interface** — automatically selected on Omarchy, with compact application chrome, square controls, and a live desktop palette shared by the main window and Settings. Supports Omarchy 3 and 4 theme locations; existing explicit Dark/Light preferences are preserved. No Quickshell extension is required.
- **Omarchy desktop controls** — compositor-owned global shortcuts, including press/release for push-and-hold and cleanup profiles, with conflict detection and no keyboard hook. Hyprland auto-paste supports native applications and recognized terminals. An optional Omarchy 4 bar widget adds record/stop, cancel, open, and live preview using the shell's own UI components.
- **Interrupted recording recovery** — Quick Record writes audio to a recovery journal during capture. On the next launch, interrupted recordings are recovered as WAV files; failed transcriptions preserve their audio, while explicitly canceled recordings are discarded.
- **Local support reports** — `--diagnostics` exports a report of app and dependency versions, selected engine settings, sanitized failure categories, and timing measurements. Reports exclude audio, transcripts, credentials, and raw logs, and are saved locally without uploading.

### Fixed
- **Omarchy window controls and Settings** — omit client titlebar buttons on the main window and dialogs. Settings no longer forces a 940-pixel minimum on smaller windows; forms scroll, overview cards reflow, and search stays within the window. Tray restore preserves maximized/fullscreen state, and field help stays inside the Wayland app. Shortcut hints distinguish desktop shortcuts from focused-window fallbacks.
- **Wayland tiling and fractional scaling** — the compositor now owns the main window's geometry. Views, History, and Compact Mode no longer resize the tile, restored off-screen positions are ignored, and small tiles scroll. Omarchy uses Qt Fusion metrics independently of GTK scaling. The splash is opaque and static, shortcut hints avoid unsupported opacity animations, and the recording indicator stays inside the app on Wayland.
- **Wayland keyboard-hook stalls** — native Wayland sessions no longer initialize or periodically refresh pynput's blocking X11 hook. Focused-window shortcuts remain available, including the default keypad bindings; editing shortcuts uses Qt key events. Linux shortcut labels use Ctrl/Alt/Super rather than macOS symbols. Other Wayland compositors retain focused-window shortcuts and manual paste.
- **Cancellation and recording failures** — isolated transcription and model-download workers can be stopped when native decoding or network calls stall. Canceling does not deliver late text or paste, and disk-write failures stop capture with a visible error while keeping recoverable audio.
- **Long audio files** — previews read headers, upload splitting decodes one bounded window at a time, and WAV metadata is written with a streaming copy. Packed stereo and integer PCM conversion now preserve duration and sample values.
- **Settings model loading** — resolving Whisper model repositories no longer imports the transcription runtime. Engine runtime detection runs in the background, with results applied to the matching engine and device.

### Changed
- **Release validation** — recording, cancellation, history, and lifecycle checks run across Windows and macOS release and source environments. Installer builds also gate the frozen application's synthetic service lifecycle and process exit before packaging.

## [2.6.10] - 2026-09-29

### Added
- **Host Mode** — **View → Host Mode** (Ctrl+Shift+H) is for a computer that only shares its engine with paired computers. It replaces Quick Record, Upload File, Meeting Mode and the History sidebar with a dashboard of what a host needs to see. The choice is remembered, and the dashboard keeps its own window size and position, the way Compact Mode does.
  - Whether sharing is on, with a button to start or stop it. The dashboard shows the address and port computers reach, the Tailscale name and address, and the identity a pairing computer should match. A port that is already in use is shown with its reason.
  - Four tiles: computers connected now, transcriptions, audio transcribed, and speed (seconds of audio per second of decoding) since sharing started.
  - The engine being served: its device, whether it supports live preview, and why it can't serve when it can't. A picker switches it to any model ready on this computer, the same way a paired computer's switch does.
  - Each connected computer, with its link, how long it has been connected, and what it has asked for. A computer's dictation and meeting connections are shown as one entry.
  - Pairing: **Pair a computer** shows the 6-digit code with its countdown. The paired computers list shows which are connected, when the others were last seen, how each paired, and what records each keeps here.
  - MCP: whether agents on this computer can search the dictations and meetings saved here, including the records paired computers keep here. It has a button to turn it on or off (the same setting as **Settings → MCP**) and a link to connect an agent. When the server can't start, the card says why.
  - Recent activity: each transcription, with its length and how long this computer took, plus failures, connections, pairings and model switches.
  - Motion follows real events: waves run from the host while a paired computer's audio is being decoded, and it ripples once when a transcription goes back. The counts are kept in memory only and start over when sharing starts again.
- **MCP server and settings page** — **Settings → MCP** enables read-only agent access to saved history and meeting insights, with live status, an OS-stored access token, and copyable agent prompts, a Claude Code command, and Cursor configuration. Starts with the desktop app when enabled and stops when the app quits. See [MCP setup](docs/mcp.md).
- **Local history API for agents (preview)** — `python main.py --api` starts a separate, token-authenticated service on localhost for searching saved transcriptions and meetings, reading full text and meeting insights, and retrieving timestamped citation segments. Includes bounded cursor pagination, date filters, explicit opt-in for paired-computer records, and an OpenAPI contract. Database access is read-only and the service stays off during normal desktop startup. See [setup and reference](docs/agent-api.md) and the [MCP integration](docs/mcp.md).
- **Parakeet and Nemotron on older NVIDIA GPUs on Linux** — a Linux x86_64 computer whose NVIDIA GPU is older than Turing, such as a GTX 10 series card, can now run Parakeet and Nemotron on the GPU. NVIDIA's CUDA release of NeMo-Speech.cpp needs Turing or newer, so these cards could only use the CPU, and a remote host with one refused GPU setup. **Settings → Downloads** on these computers now offers **NVIDIA Speech GPU (Vulkan)**: NVIDIA's own NeMo-Speech.cpp 0.1.0 Vulkan release, pinned by size and SHA-256 (18 MB to download, 58 MB installed). A remote host with such a card offers it as its GPU runtime. Choosing the GPU, or Auto once it's installed, runs on it. It needs the NVIDIA driver and the Vulkan loader, not GPU Acceleration's CUDA libraries.
  - The runtime selects the NVIDIA card. On a laptop, the Intel iGPU is listed as the first Vulkan device, and the model would have run there, slower than on the CPU.
  - Measured on a GTX 1050 Ti (4 GB) with an i5-9300H, for a 22.6-second dictation: Parakeet decoded it in 1.2 s on the GPU and 5.1 s on the CPU; Nemotron in 3.6 s and 10.2 s, and its live preview step took 26 ms instead of 86 ms. Peak GPU memory was 1.35 GB. On a 90-second recording the GPU and CPU transcripts differed by 1 word of 221 (Parakeet) and 5 of 194 (Nemotron, mostly "um" and "uh"), plus some punctuation.

  Computers with a Turing or newer GPU, without an NVIDIA GPU, or on Windows or macOS see no change, and nothing is installed without asking.
- **Remote engine: keep records on the host** — a computer paired with a host can now choose where its dictation history, recordings and meetings are kept: **This computer** (the default), the host, or **Both**, under **Settings → Dictation → Remote engine → Where records are kept**. Everything is still saved on this computer first, so nothing is lost while the host is asleep or away. Records are then sent over their own encrypted connection, never the one dictation uses, and a dropped transfer resumes where it stopped. The host checks each file against its SHA-256 before it stores the record.
  - **Host**: once the host has stored a dictation or meeting, the copy here is deleted. History and Past Meetings list it from the host, marked "On jed". Opening such a meeting downloads a viewing copy, which is sent back if edited and dropped again on the next start. **Transcribe again** fetches the recording.
  - **Both**: records stay here and are copied to the host. Deleting one deletes both copies, and a meeting edited later is sent again without its audio.
  - A meeting is sent once nothing more will be written to it: it has ended, its audio is transcribed, and its insights are done. Its copy here stays while its dashboard is open.
  - **Move existing records** sends what is already on this computer; **Bring records back** moves everything the host keeps for this computer back here.
  - On the host, **Keep records for paired computers** is off by default. The records it keeps appear in its own History and Past Meetings, marked with the computer they came from, and follow that computer's recording limits. Each computer can list, fetch and delete only its own. The paired computers list shows what each one keeps there, and removing a computer asks whether to keep or delete its records. The host's own "Clear history" leaves them alone.

### Changed
- **The OpenAI SDK loads when a session uses it** — the `openai` package now loads when the app first needs an OpenAI-compatible client instead of at startup. Importing the app's startup code went from 1.28 s to 0.60 s on the development PC (median of five fresh starts), with about 28 MB less memory in use. A session on Local Whisper, Parakeet, Nemotron, or a remote engine never loads it unless it uses AI cleanup, even with API keys saved: the OpenAI transcription engine and AI cleanup now create their clients when first needed rather than at launch. When the OpenAI engine is selected, or AI cleanup can run (it is on, a cleanup profile has a shortcut, or Quick Record uses a profile), the package loads in the background once the window is open, so the first dictation doesn't wait for it. Opening Settings or the Meeting Mode dashboard no longer loads it either; AI insights load it when a meeting first uses them.
- **The Standard meeting agent gets the same feedback as Pi** — when the model tries to change something outside a polish or notes pass, the Standard (direct) agent now tells it the change was refused, as the Pi agent already did, instead of dropping it silently. Re-run insights get the same evidence repair as a live meeting, and when past-meeting recall or the knowledge folder is unavailable the model is told so in plain text.
- **Downloads resume more safely** — component and model downloads now use the same checks as app updates when they resume: the server's `Content-Range` and `Content-Length`, a partial file that is a regular file, and a flush to disk before the file is verified.

### Fixed
- **Re-run speakers uploaded meeting audio without consent** — on a finished meeting, the desktop **Re-run speakers** button (and the speaker step's **Retry**) sent the meeting's system audio to OpenAI whenever an OpenAI API key was saved, even with speaker labels set to on-device and audio-upload consent never given. The end of a meeting and the dashboard already checked both. All three now go through one check: speaker labels set to OpenAI, the OpenAI model not yet retired, consent given, and a key configured. Otherwise nothing is uploaded.
  - The desktop button is hidden when speaker labels are on-device, and disabled with the reason when consent or a key is missing. A refused speaker step shows as done with its reason instead of failed, and "Uploading system audio" appears only when an upload actually happens.
  - Retrying the high-accuracy re-transcription no longer relabels speakers when speaker identification is off.
  - The dashboard's speaker re-run now waits its turn: it returns an error while another post-meeting step is running on that meeting, and a desktop retry says so instead of starting a second run.
- **Local engines warned about splitting large files** — a file over 23 MB showed an "N chunks" warning in the Upload tab and a "Processing large file" notice, even on Local Whisper, Parakeet, Nemotron, and remote engines, which transcribe any length in one pass. Only the OpenAI engine splits files, so the others now show "One pass". Dropping a file no longer decodes all of it just to count chunks, so its preview appears sooner. With OpenAI, canceling while a large file is being split stops before any chunk is uploaded, and a missing API key fails at once instead of after splitting.
- **Settings pointed to a Speaker Identification download that doesn't exist** — Settings → Meeting Mode told users to install Speaker Identification from Downloads, which never offered it. It now says the WeSpeaker model (about 26 MB) is ready on this computer, or that it downloads from Hugging Face when the next meeting starts.
- **Speaker corrections on a past meeting's dashboard now save** — they were silently rejected. On the same dashboard, a tailored report that a restart interrupted shows as failed ("Ask for it again") instead of running forever, a saved snapshot that can't be read no longer breaks the transcript, and **Keep for later** on such a meeting saves a fresh snapshot instead of failing.
- **An old Pi meeting agent no longer leaves meetings without AI insights** — the meeting agent now requires the Pi bundle from September 14 (`node22-pi2`) or later. An older install falls back to the Standard agent, and Downloads offers the update, instead of starting meetings whose AI insights could never come online.
- **Certificate errors while downloading components named the wrong source** — the message said downloads come only from PyPI; it now names the host being contacted and also appears when the TLS handshake itself fails.
- A consolidation that times out always reports the timeout, even when the canceled call returns during its grace period.

### Removed
- **Rolling transcript revisions** — the experimental pass that rewrote live meeting transcripts has been off since August because it made some meetings worse (by up to 4.9 points of word error rate). Its code and the meeting benchmark's `--enable-revisions` option are gone.
- **The fallback meeting dashboard** — a source checkout whose `webui` bundle is missing now shows a one-line build instruction instead of an older built-in dashboard.
- **Developer benchmarks and probes nobody runs** — the one-off TypeSafe probe scripts, the Gemini audio evaluations, the legacy accuracy and model benchmarks (use `scripts/benchmark_local_asr*.py`), and old audio probe scripts. The AMI human-label harness that the TypeSafe thresholds cite stays.
- **Duplicated internals** — the end of a meeting and its retries now share one set of re-transcription, speaker, polish, and agent-call steps; the Standard and Pi meeting agents share one tool policy; components and app updates share one verified downloader; setting defaults live in one table; and the export dialogs, Downloads rows, and waveform overlay share their code. Support for the first Pi bundle protocol (`node22-pi1`) went with it. The app's own code is about 3,400 lines smaller.

## [2.6.09] - 2026-09-27

### Added
- **Remote engine** — dictate on one computer while another computer on your network does the transcription. On the faster computer, turn on **Settings → Dictation → Remote engine → Share this computer's engine** and click **Pair a device**. On the other, enter that computer's address and the six-digit code, then pick **Remote computer** as the recording engine. The host serves whichever engine it has selected (Parakeet, Nemotron, Qwen3-ASR, Moonshine, or Local Whisper), and dictation, long-dictation incremental decoding, and the live preview work as they do locally. With **Remote computer** selected, the main window's Model field lists the models the host has downloaded, grouped by engine, with the one it runs selected. Choosing another switches the host to it, just as choosing it on the host would, and the status line names the model it is switching to until the host has loaded it. The host's own window follows the change. A host that is recording or in a meeting keeps its model and says why. Measured against a local decode of the same 70-second dictation, Parakeet returned identical text with 16 ms added. The connection is encrypted with the host's own certificate, which the client pins when it pairs; both screens show the same identity code to compare. Each paired computer gets its own key, stored only as a hash on the host and removable from the paired computers list at any time. If the host is asleep or unreachable, the engine card says so and the app reconnects on its own (see below). Meeting Mode still uses an engine on the computer running the meeting.
- **Remote engine over Tailscale** — when Tailscale is running, the Remote engine page lists the computers on your tailnet that are sharing their engine, with the engine each one serves. A computer signed in to the same Tailscale account pairs with one click and no code: the host asks its local Tailscale which account owns the connecting computer, accepts only its own account's untagged computers, and only for connections that arrived over the tailnet. Other people on a shared tailnet still need a code, and the host can turn code-free pairing off. The host now tells paired computers its LAN and Tailscale addresses, so a laptop paired at home falls back to Tailscale when the home address doesn't answer, or answers with a different computer's certificate. The token is sent only after the pinned certificate matches. Without Tailscale, the page explains how to add it.
- **Remote engine: the connection, live** — with **Remote computer** selected, the engine card draws the link to the host: this computer, a wire, and the host's rack. Beside it, the line names the host, whether the connection runs over your home network or Tailscale, and its round trip, for example "Connected to jed · Tailscale · 24 ms". Nothing moves unless something happened on the connection. The wire draws itself across the first time the host answers, and a soft pulse runs home each time a keepalive comes back (every 20 seconds). While the host is transcribing, packets run out and the status reads "Transcribing on jed…"; one comes back when the text arrives. If the host goes away between dictations, the card shows it as soon as the connection closes, or within 40 seconds for a host that went to sleep, instead of at the next recording. The app then reconnects by itself after 2, 5, 15 and 30 seconds and then every minute, with a countdown. Clicking the link, or pressing record, tries at once. Under a remote dictation, the stats line says where the time went, for example "on jed · 13 ms network", and the Upload File card adds the host's name to its result. On the host, a row slides into the engine card while a paired computer is connected ("Sharing this engine with laptop"), and it reads "Transcribing for laptop" while it decodes that computer's audio.
- **Remote engine: less work on the client** — a computer using a remote engine no longer does what only a local engine needs:
  - It sends the host no warmup decode when it connects, since the host warmed its own worker.
  - A canceled transcription stops waiting but keeps the connection, so the next recording starts at once instead of reconnecting first.
  - Meeting Mode no longer disconnects it to free memory it doesn't hold.
  - Runtime installs, model downloads, and Local Whisper settings changes no longer reconnect it.

  A scripted session against a host taking 250 ms per decode (select the engine, dictate, cancel, dictate, run a meeting, dictate) used one connection and four decodes on the host, where it had used three connections and seven. The record press right after the cancel is no longer turned away. Against a real Parakeet host on the same computer, connecting took 8 ms with no decode. An 83-second recording came back in 563 ms, identical to the local decode, and a cancel returned in 48 ms.
- **Parakeet and Nemotron on Linux** — Linux x86_64 now offers the NVIDIA Speech CPU and GPU runtimes in **Settings → Downloads**, so a Linux desktop or home server can run Parakeet and Nemotron locally or share them as a remote engine. The runtimes are NVIDIA's own NeMo-Speech.cpp 0.1.0 Linux release archives, pinned by size and SHA-256. They are 12 MB (CPU) and 134 MB (GPU, with its own CUDA runtime) once installed, and the app's own Python runs the worker. The GPU runtime needs the NVIDIA driver and a Turing or newer GPU, and says so if the driver is missing. Verified under Ubuntu 24.04 (WSL2) on an RTX 2060 with the app's installer and worker:
  - Parakeet transcribed a 70.7-second dictation in 0.9 s on the GPU and 7.4 s on the CPU, with identical text.
  - Nemotron's native live preview updated in 88 ms per step.
  - A Linux host served a Windows laptop the same text as the laptop's own decode.

  New Linux installs still default to Local Whisper.
- **GPU Acceleration on Linux** — Linux x86_64 now offers **GPU Acceleration** in **Settings → Downloads**, the same component Windows has. It contains the CUDA 12.9 cuBLAS, NVRTC and runtime libraries from NVIDIA's PyPI wheels, pinned by size and SHA-256: 674 MB to download and 1.1 GB installed. Before, a Linux machine with an NVIDIA GPU logged "install requirements-gpu.txt" and transcribed on the CPU. The app loads the libraries at startup, or right after the install without a restart. Verified in Ubuntu 24.04 (WSL2) on an RTX 2060 with no CUDA installed otherwise: the real download installed in 37 s, and Local Whisper decoded 30 seconds on the GPU in 0.57 s with cuBLAS loaded from the component. `requirements-gpu.txt` still works for source installs.
- **Use this GPU** — when Local Whisper finds an NVIDIA GPU but not the CUDA libraries it needs, it offers one action that does everything: it installs GPU Acceleration, downloads the model the card should run, and loads it on the GPU. The offer lists each download, and says what the card will run and how much memory it needs, for example "Run turbo on the GPU at int8_float32, about 1.4 GB of its 4.0 GB". This used to take three separate steps. On a new install the first of them, the model download prompt, didn't mention that the GPU couldn't be used yet. **Keep using the CPU** is remembered, and GPU Acceleration stays available in Downloads.

### Changed
- **Local Whisper states its compute type before loading** — on **Auto**, Local Whisper chooses from what the card supports and has room for. It uses float16 where the card has it, and int8_float16 when float16 wouldn't fit. On cards without float16, such as the GTX 10 series, it uses int8_float32. The log says so up front, for example "Using NVIDIA GeForce GTX 1050 Ti (4.0 GB) for Local Whisper: turbo at int8_float32, about 1.4 GB of GPU memory (this GPU has no float16)". Before, it announced float16 and turbo on every card and then fell back. An automatic model steps down from turbo only on a card too small for it.
- **Memory guidance for this computer's GPU** — for each Whisper model, the Downloads inspector now gives an estimate for this computer's NVIDIA GPU, at the compute type it will actually run. It used to quote OpenAI's float16 reference table, which lists turbo at 6 GB and medium at 5 GB, so medium looked like the safe choice on a 4 GB card. In fact faster-whisper runs turbo in 1.4 GB there. Medium has 24 decoder layers to turbo's 4, and needs more memory than turbo. The estimates are within 8% of peaks measured on a GTX 1050 Ti (Linux) and an RTX 2060 (Windows).
- **Remote engine: paired computers learn about engine changes** — when the host finishes loading a different engine or model, or moves the same one to another device or compute type, it closes the connections of idle paired computers that are still on the old one. They reconnect within a few seconds and show the new engine, reading "jed switched engines. Reconnecting..." in the meantime. Before, they found out only at their next dictation. A computer in the middle of a request keeps its connection. The host's sharing line now gives the compute type, as the main window does ("Sharing Whisper turbo on cuda (int8_float32) at ...").
- **Remote engine: the LAN address, not the VPN's** — the host now finds its address by listing its network interfaces instead of following the default route. A VPN that holds the default route no longer replaces the LAN address, either in the sharing line or in the addresses paired computers fall back on. For example, Proton VPN's 10.2.0.2 had replaced a laptop's 192.168.0.118. Docker and virtual-machine bridges are skipped. When the only address is a VPN's, the sharing line says so. The Meeting Mode dashboard's LAN link uses the same address.
- **Source runs keep their settings in one place** — a source tree run as the app, rather than a git checkout, now uses the same per-user folder as the packaged build (`~/.local/share/OpenWhisper`, `%LOCALAPPDATA%\OpenWhisper`) wherever it is started from. Before, it wrote its settings to the working directory, so a launcher had to `cd` into that folder first. A git checkout keeps its data inside the checkout, whatever the working directory, so a development copy never touches the installed app's database. A checkout or working directory that already has `openwhisper_settings.json` keeps using it. Set `OPENWHISPER_DATA_DIR` to choose the folder yourself.
- **faster-whisper loads when Local Whisper does** — faster-whisper and the CTranslate2 library under it now load with the first Local Whisper model instead of at startup. A session on another engine (a remote host, Parakeet, Nemotron, or the OpenAI API) no longer loads them, which leaves about 15 MB less in memory at startup.
- **Cloud intelligence is now AI insights** — the Meeting Mode switch, its consent dialog, Settings, status messages, and the browser dashboard use the new name, because the feature can already run on a model on this computer (Ollama or another local OpenAI-compatible server) as well as on a cloud provider. A line under the switch names the provider and model it will use and what leaves the computer ("sends transcript text, never audio", or "transcript text stays on this computer" for a local server), and **Change…** opens Settings → Meeting Mode → Intelligence. Searching Settings for "cloud intelligence" still finds that page. Saved settings and past meetings are unaffected.
- **Meeting Mode setup is tidier** — the AI insights switch and the meeting brief now sit in panels that match Quick Record's cards. The brief is a labelled field with a visible border (before, only its placeholder text showed), sized in lines so it grows with the UI font size, and Tab moves on to Start Meeting instead of typing a tab character. Because the brief only steers AI insights, it is hidden while the switch is off and is not sent with the meeting; anything typed comes back when the switch is turned on again. During a meeting the switch stays below the meeting controls with the model beside it.
- **Fewer phantom transcript lines** — Meeting Mode drops lines Whisper invents over silence or noise ("Thanks for watching", a lone "you", or one phrase repeated to the end of a window) before they are saved or cited. The same words are kept when the decoder is confident someone was speaking.
- **No duplicate "Me" lines without headphones** — the end-of-meeting re-transcription removes microphone lines that repeat what system audio was playing at that moment, so remote speakers are not also credited to you. Short replies such as "yes" or "okay, sure" are kept.
- **Language in auto mode** — when a meeting was clearly in one language, the end-of-meeting re-transcription uses it instead of guessing again for each stretch of audio. Bilingual meetings keep automatic detection.

### Deprecated
- **Older OpenAI transcription models retire February 26, 2027** — OpenAI is shutting down Whisper, GPT-4o Transcribe, and GPT-4o Mini Transcribe. Until then they stay in the API model list marked "retiring". From that date the list offers only GPT-Transcribe, and a saved choice of a retired model uses it instead. If OpenAI switches a model off before this computer's clock reaches the date, the transcription is retried once with GPT-Transcribe. GPT-Transcribe costs $0.0045 a minute; GPT-4o Mini Transcribe costs $0.003 and the others $0.006.
- **OpenAI speaker identification ends February 26, 2027** — OpenAI is retiring gpt-4o-transcribe-diarize, and GPT-Transcribe cannot label speakers. Until then the Meeting Mode option keeps working and shows the end date. After that, meetings use on-device speaker labels (WeSpeaker), and the OpenAI option leaves Settings. If OpenAI switches the model off early, the post-meeting step is marked skipped, not failed, and the on-device labels are kept.

### Fixed
- **Settings fits smaller screens** — the Settings window now shrinks to fit the screen it opens on. On a 1920×1080 laptop panel at 150% scale, which is 1280×720, it was cut off on the right, and Hyprland placed it above the top of the screen.
- **Title bar stylesheet warning** — the app no longer logs "Could not parse stylesheet of object CustomTitleBar" on every launch. The title bar applied its themed stylesheet after its menus and buttons, and they read it before its colours were filled in.
- **Full names in narrow dropdowns** — open lists in narrow fields, such as the API model on the Upload and Quick Record tabs, now widen to fit their longest entry instead of shortening entries in the middle until two models look the same.
- **Speaker labels after End** — the high-accuracy re-transcription no longer has its speaker labels overwritten by the rougher live ones; only your own speaker corrections take priority. Lines kept because you corrected their speaker also keep their card citations.
- **Live speaker grouping** — regrouping speakers during a meeting no longer fails for the whole group when one line is still being transcribed, and each new line gets the regrouped speaker rather than the one it had a moment earlier.
- **Transcript fixes reach the AI note taker** — when live transcription revises a line that was already sent, the corrected text is sent again instead of being skipped.
- **A late failure no longer reopens a finished meeting** — if a step fails after a meeting has been saved as ended, it stays ended and offers a retry instead of being marked as needing recovery.
- **Recovered meetings get their insights** — finishing an interrupted meeting from the recovery prompt now continues into the same post-meeting steps a normal End runs (re-transcription, cleanup, and the summary), following your Meeting Mode settings.
- **One retry, wherever you start it** — retrying post-meeting steps from the dashboard now uses the same model, language, and accuracy settings as Past Meetings and frees the dictation model before re-transcribing. The two can no longer run on the same meeting at once, and the dashboard waits while a meeting is still finishing.
- **Meeting summary numbers** — the final summary counts meeting length without pauses and no longer counts removed cards or dismissed questions.
- **Pause from the dashboard** now also updates the desktop Pause button.
- **AI insights consent** — turning AI insights on from the browser dashboard now requires the consent given once in the desktop app.
- **Citation checks** run oldest first and keep the latest edit of a waiting card, so a busy meeting cannot starve earlier cards.
- **Linux system audio (Meeting Mode preview)** — the Others channel now keeps what the computer plays. PulseAudio handed the audio over about a second at a time, and all but the start of each second was discarded, so only 6% of system audio survived; now 98% does (measured on PulseAudio 17). Unplugging the output in use no longer switches Others to recording your microphone; capture moves to the new default output instead. Restarting PulseAudio or PipeWire during a meeting no longer closes OpenWhisper: capture reconnects, and **Retry detection** works without restarting the app. Setups without `pactl` or systemd user services are no longer told that no audio server is running, and a stopped audio server is no longer reported as a missing SoundCard package. `scripts/probe_linux_loopback.py --capture 30` checks a machine end to end.
- **The record hotkey restarts a stopped engine** — pressing the record hotkey while Parakeet, Nemotron, Qwen3-ASR, or Moonshine wasn't running, for example right after canceling a transcription, said "Reloading speech engine..." but reloaded nothing until you pressed Record in the window or changed an engine setting. The hotkey now starts the reload itself, and once the engine has loaded the next press records.

## [2.6.08] - 2026-09-22

### Fixed
- **Minimize to Tray leaves the Dock on macOS** — hiding the window to the menu bar now removes OpenWhisper from the Dock (and Cmd-Tab) as well, instead of leaving a Dock icon whose click and "Show All Windows" had nothing to bring back. The icon returns as soon as the window, or a window opened from the tray such as Settings, is shown again; the recording overlay does not bring it back.

## [2.6.07] - 2026-09-22

### Fixed
- **Restore from the menu bar on macOS** — clicking the OpenWhisper menu-bar icon now brings the window back after Minimize to Tray, the minimize hotkey, or closing the window. Previously the click only opened the tray menu, and the double-click that restores the window on Windows never arrives on macOS. Right-click or Ctrl-click the icon to open the menu.

## [2.6.06] - 2026-09-22

### Fixed
- **Repeated app windows on macOS** — packaged apps no longer open repeated copies when Live preview or transcription starts a Python multiprocessing helper. Helpers now run before application initialization, and release self-tests exercise a spawned worker and shared lock.
- Settings redraws reuse cached component and credential status and combine pending navigation refreshes, reducing repeated lookups while the window updates.

## [2.6.05] - 2026-09-22

### Added
- **Search every setting** — press Ctrl+K (or Ctrl+F) anywhere in Settings, or click the search box above the rail, to find a setting, a model, a component, or a help note by name. Each result says where it lives, Enter opens it and highlights the tile, and model results open Downloads on that model.
- **Takeaways in Meeting Pulse** - highlights explicitly stated key insights, lessons learned, and conclusions, with source playback, probability previews, saved history, and exports.
- **Say what you want from a meeting before it starts** — the Meeting Mode tab now has an optional brief ("we decide the vendor today — capture who objected and why, and skip the status round-robin"). It reaches the AI note taker and the live copilot from the first checkpoint, so they watch for the moment you named as the meeting reaches it instead of applying your intent in hindsight, and it still frames the final report. The host can add or rewrite it on the dashboard at any time and the agent re-reads it immediately, without waiting for someone to speak. Guests can see the brief but cannot change it, and it appears at the head of the Markdown export.
- **Ask for a report** — after a meeting ends, describe the document you want in your own words ("every commitment we made, who owns it, and by when") and an agent reads that meeting's whole record — transcript, notes, decisions, action items, risks, questions, and participant corrections — then writes it. Long meetings stay reachable through transcript search and time-range reads rather than being truncated, and past-meeting recall and the knowledge folder are available when you have enabled them. Reports are saved with the meeting, appear in the Markdown export and the Full meeting download, and can be copied or downloaded on their own. Host-only, one at a time, and never shown to dashboard guests.
- **Keep saved recordings by folder size** — Settings → Recording → Keep recordings now offers **By folder size** alongside Keep all and a set number of recordings (renamed **By count**). Choose a limit in MB and the oldest Quick Record audio files are deleted once the recordings folder grows past it; the newest recording is always kept, even if it alone is larger than the limit. The tile shows how many recordings are saved and how much space they use. Transcription history text is unaffected.

### Changed
- **Settings, Model Manager, and Downloads are one window** — Settings now opens on an **Overview** of what is running: the dictation and meeting voice models, AI cleanup, meeting intelligence, hotkeys, which of those stay on this computer and which are sent to a cloud provider, downloaded models by backend, and installed components. Every card opens its page. The rail is grouped by feature (Dictation, Meeting Mode, Models & storage, App), so each model choice sits on the page for the feature it powers: the cleanup chat model is on **AI cleanup**, the meeting chat model and agent core are on **Intelligence**, and the dictation and meeting speech models are on **Voice model** and **Voice & speakers**. **Downloads** and **Runtime** are pages of the same window, and the Hugging Face download policy moved from Advanced to Downloads. The Downloads rail item shows live download progress, and the model profile docks beside the catalog when there is room and slides over it when there is not. The separate Model Manager window, its footer button, and the File menu entry are gone; File → Downloads… and every link that used to open Model Manager now open the matching Settings page.
- Renamed the source entry point to `main.py`. Launch with `python main.py` or `uv run python main.py`; the `ow` and `openwhisper` source launchers use the new entry point.

### Removed
- **Sensitive-dictation gate** (Settings → AI cleanup → Keep sensitive dictation out of cloud cleanup). Screening sent every cloud-bound dictation to TypeSafe before cleanup, so the text left the machine either way, and it added a network round trip to each cleanup. Dictation is no longer sent to TypeSafe at all; a saved setting for it is ignored.

### Fixed
- **Long local dictation matches the saved recording**: completed speech windows are verified against the saved WAV before their early results are reused. If platform resampling differs, transcription uses the saved file instead.
- **AI cleanup can no longer hang a dictation** — a slow cleanup model could hold "Cleaning up..." indefinitely, because OpenRouter answers at once and then keeps the connection open while the model works, which the 8 s request timeout never caught. Cleanup now gives up after about 17 s and pastes the raw transcript. Cancel during cleanup now ends the job at once; before, it only changed the label, and every later record press was refused as "already in progress" until the provider finished.

## [2.6.04] - 2026-09-19

### Added
- **Quick Record WAVs carry origination date and time** — Saved dictation files now include LIST INFO and Broadcast Wave origination tags, so File Explorer can sort the recordings folder by Media created. Upload File copies of the user's original audio are unchanged.
- **Speaker identification can be turned off** — Model Manager → Meeting voice now includes Off (Me / Others channel labels only). Meetings skip WeSpeaker clustering and the post-meeting OpenAI pass, and keep microphone as Me and system audio as Others.
- **Show in Folder** on history cards — right-clicking an entry in the Quick Record history sidebar now offers Show in Folder, which reveals that entry's saved recording in the file manager (selected on Windows and macOS, containing folder elsewhere). The item is greyed out for entries with no recording on disk.
- **Show in Folder** on past meetings — right-clicking a meeting in the Past Meetings sidebar now offers Show in Folder, which opens that meeting's own recording folder so its audio files are immediately visible. The item is greyed out for meetings whose recordings have been cleared.
- **Either replay player, on demand** — the conversation rail's audio bar now carries a pop-out button that opens the large replay panel, which previously appeared only after clicking a pulse or the meeting timeline. The panel gained a matching control that hands playback back to the small bar. Both keep the recording exactly where it was, so switching players never restarts or moves the audio; closing the panel still stops it.
- Meeting replay includes a timeline overview for jumping to recorded speech, and spoken-command help and status feedback make note-taker requests easier to discover and follow.

### Changed
- **Top insights moved into Captured** — the three-card row that sat between the meeting summary and Meeting Notes is gone. The same ranked insights are now highlighted at the head of the Captured rail under a **Top insights** heading, with the rest of the stream below under **Everything captured**. Nothing is shown twice, the ranking is unchanged, and the centre column is left to the meeting pulses, summary, and notes.
- Meeting insight review no longer caps the number of clarification questions.
- Long transcript cleanup uses bounded, overlapping blocks to keep each polishing request manageable.

### Fixed
- Settings descriptions refresh their wrapped height after layout changes, preventing clipped text on Linux.
- Windows microphone capture handles unavailable PortAudio timestamps without discarding audio or inserting silence.
- Parakeet meetings show live speech previews, and streaming previews preserve every returned event.
- Meeting pulses recognize spoken budget amounts in requests and reported disagreements involving people outside the meeting. Pulse checks retain queued and revised transcript windows, advance through silence, and catch up after finalization, including the last partial minute.
- Spoken note requests now appear directly in Meeting Notes as soon as the committed command is recognized, with a timestamp and spoken-note label, without waiting for the AI notes pass.
- Spoken “add a note that…” requests capture the dictated content, including polite and split-segment requests. Spoken notes remain editable by the user and survive AI summary rewrites and finalization cleanup.
- Selecting a Meeting Pulse opens a floating replay player with play/pause, a seekable timeline, elapsed/total time, and ten-second skip controls in live meetings and history. Closing stops playback, and recording failures offer a retry.
- Settings now says when TypeSafe features cannot run for want of a key. Meeting Mode → Fast judgments shows a notice while `TYPESAFE_API_KEY` is unset, the nav rail reads "No key", and the **Test** button on the API keys page verifies a TypeSafe key instead of doing nothing (TypeSafe is not an OpenAI-compatible endpoint, so it had no verification path).
- The sensitive-dictation gate no longer implies protection it is not providing. When the switch is on but TypeSafe is off or unkeyed, the tile states that nothing is being screened and that dictation is reaching the cloud endpoint unchecked. Cleanup behaviour is unchanged — only the messaging was missing.
- Corrected stale Settings copy that pointed at "Meeting Mode → Intelligence" for TypeSafe switches, which live under "Fast judgments".

## [2.6.03] - 2026-09-18

### Fixed
- Meeting Mode opens correctly in packaged desktop builds without a console. The dashboard now uses the application logging configuration, avoiding the startup error "Unable to configure formatter 'default'".

### Added
- Optional advisory citation badges, semantic history search, open questions radar, and clickable live highlight pulses, under Meeting Mode → Fast judgments. Each feature is off by default and describes its TypeSafe/Jev text sharing.
- Spoken “recap” requests now generate a cited live note. Explicit “replace X with Y” transcript commands create reversible spoken correction notes, with dashboard feedback.

## [2.6.02] - 2026-09-18

### Added
- **Experimental TypeSafe fast judgments** (Settings → Meeting Mode → Intelligence, off by default; key under API keys as `TYPESAFE_API_KEY`). A shared client asks a decision model narrow yes/no and multiple-choice questions about short transcript excerpts in about 0.2 s and never generates text. Every judgment falls back to the existing deterministic behaviour when disabled, unkeyed, or unanswered, and nothing is sent while a meeting's cloud intelligence is off.
- **Semantic topic-change trigger** for early checkpoints. Replaces the content-word overlap rule when TypeSafe is on; on human-labelled AMI meetings it doubled the precision of early checkpoints at similar recall.
- **Spoken instructions to the note taker.** Say "note taker, mark that as a decision", "…add that as an action item", "…put that in the notes", or "…new topic: budget". Only segments that name the assistant are judged; results land as proposed items citing the spoken segments.
- **Sensitive-dictation gate** for cloud cleanup (Settings → Dictation → AI cleanup). Dictation bound for a remote cleanup model is first sent to TypeSafe to check for credentials, identifiers, and personal details; flagged text is returned raw without reaching the cleanup model. Local endpoints are never screened. If the check is unavailable, cleanup proceeds.
- **Experimental end-of-meeting insight review** (Settings → Meeting Mode → After End, off by default). With TypeSafe sharing consent and meeting cloud intelligence enabled, the dashboard asks source-linked questions about uncertain action items, decisions, and risks. Answers update the linked insight, preserve protected user clarifications in reports and exports, and can be revised later from Past Meetings. Recording and saving do not wait for review; stale questions cannot overwrite newer edits.
- Human-label benchmark harness under `benchmarks/typesafe_human_labels/` with the write-up in `docs/typesafe-human-label-benchmark.md`.

### Changed
- Reorganized the README around platform installation, running from source, and everyday usage.

### Fixed
- Insight-review controls no longer force the Settings window wider than its default size on Linux.

## [2.6.01] - 2026-09-14

### Added
- Cleanup profiles with dedicated recording hotkeys, so each shortcut can apply its own cleanup instructions. Profiles appear in Quick Record when AI cleanup is enabled.
- Meeting dashboard **Offer insight to agent**: select any text on the dashboard to correct a misheard term or brief the AI about what is being discussed. Term corrections apply across the transcript, exports, and speech previews, prime the local speech recognizer with the right spelling for the rest of the meeting, and stay reversible from the Notes card. Every insight prompts the meeting agent to reconsider its topic, summary, and notes without waiting for new speech.
- Optional speech-model setup explicitly identifies the required runtime and prompts to install it when downloading a model or selecting an already-downloaded model. Existing runtimes and active installs are reused.
- Apple Silicon Mac NVIDIA Speech CPU component and isolated native worker, allowing Parakeet to reuse downloaded GGUF weights. Unsupported runtimes report their platform limitation instead of pointing to an absent Downloads installer.
- Mac updates download and SHA-256 verify the release DMG, then open it with instructions to replace the app in Applications.
- Ollama, Groq, OpenCode Go and OpenCode Zen for dictation/upload cleanup, learned-rule polishing and Meeting Mode text features, with independent remembered model choices and secure cloud credentials.
- Shared Chat Completions, Responses, Anthropic Messages and Google GenerateContent adapters preserving tool calls and signed reasoning. Pi receives model protocols, capabilities and session headers; an updated sidecar bundle is required for the new providers.
- Asynchronous model discovery, editable shared Ollama URL, unsupported-route validation, catalog retention after refresh failure and protection against stale catalog replies.
- Light theme. **Settings → General → Appearance → Theme** offers Dark, Light, and Match system; Match system follows the operating system as it changes. Every window, dialog, the loading screen, the waveform overlay, and rendered Markdown follow the choice without a restart. New installs stay dark.

### Fixed
- Live transcription previews remove overlapping phrases and drain accepted audio when recording stops.
- Meeting checkpoints wait for enough context, and transcript corrections use coverage checks to avoid replacing speech with incomplete redecodes.
- macOS Accessibility setup gives clearer guidance for auto-paste.
- Meeting transcript cleanup reports an incomplete pass when a later block fails or times out, while retaining completed edits. Internal decoder errors no longer trigger compatibility retries that repeat work.
- Dashboard full-meeting export stays disabled after a transcript loading failure, preserves loaded speech, and offers a retry.
- History and meeting export sections finish their visibility and sizing transitions when another control interrupts an animation.
- Packaged HTTPS update checks and component downloads load the bundled CA certificates in addition to system trust, avoiding build-machine certificate paths on Mac.
- UI tests use temporary settings and close meeting windows before removing mocks, preventing test runs from replacing the app's remembered tab with Meeting Mode. Starting dictation from another tab no longer briefly selects Meeting Mode.
- Saved-meeting finalization retries retain the recorded provider, model and endpoint instead of adopting current defaults. New snapshots retain protocol and model capabilities.
- Text generation rejects refused, empty or truncated cleanup output and preserves raw text; meeting requests share the existing overall deadlines across tool rounds.

## [2.6.0] - 2026-09-05

### Changed
- Cloud transcription choices are grouped under **API**, with a separate API model selector in both transcription tabs and Model Manager. Existing API selections retain their model.
- Added **GPT-Transcribe** as the default for new API selections, alongside GPT-4o Transcribe, GPT-4o Mini Transcribe, and Whisper, with JSON response handling for single files and chunked uploads.
- Parakeet TDT v3 is the default backend for new installations on Windows x64, where its runtime ships; macOS and Linux keep Local Whisper. Saved Backend selections are unchanged.
- The real-time transcription preview runs on the loaded Parakeet or Nemotron Streaming engine when one of them is the dictation backend, so no separate preview model is loaded and preview windows return in about half the time of tiny.en. Local Whisper keeps its tiny.en preview; Qwen and Moonshine have no dictation preview.
- With Nemotron Streaming as the dictation backend, the live preview follows the engine's native stream instead of re-decoding 3-second windows: text appears after about 1.6 s instead of 3 s, interim words are revised in place rather than repeated at window seams, and the stream is finished when recording stops so the last phrase shows. Parakeet keeps the window preview.

### Added
- A **Live preview** checkbox beside **AI cleanup** in the Quick Record engine card. It is the same setting as Settings → Recording → Live preview, so either control updates the other and the preview engine reconfigures at once; it locks while a recording is in progress.
- Live preview benchmark (`benchmarks/LIVE_PREVIEW.md`) replaying a clean, noisy, meeting, and silence corpus through the production preview worker for tiny.en and the optional engines, with window and native streaming paths and a Markdown report.
- Downloads has a **Backend** filter beside the search box (Whisper, Parakeet, Qwen3-ASR, Nemotron Streaming, Moonshine) and a **By backend** sort that keeps each family's models together.
- Four optional local speech backends on Windows x64: Parakeet TDT v3, Qwen3-ASR (0.6B/1.7B), Nemotron 3.5 Streaming, and Moonshine Streaming (Small/Medium). Model Manager and Downloads include independent selections, verified runtime/model installation, CPU/NVIDIA device controls, cancellation, and offline inference.
- Nemotron and Moonshine live Meeting Mode previews, plus Parakeet meeting transcription, with engine release/restoration and compatible recovery/refinalization.
- Reproducible local transcription benchmarks and measured comparisons against Whisper Base CPU and Turbo GPU.
- Meeting finalization offers **Continue in the background** after local transcription finishes, freeing Meeting Mode for another session while cleanup and reports finish. Background outcomes remain available in Past Meetings.

## [2.5.2] - 2026-09-04

### Fixed
- Windows setup replaces the managed runtime cleanly, removes obsolete dependencies, and restores its backup if installation fails. User data and legacy GPU libraries are preserved.
- Setup retires interrupted native updates so an old recovery cannot undo a newer repair.
- Canceling or retrying an update cannot trigger a stale restart. Prepared updates and locked leftovers are cleaned up safely.
- Interrupted downloads resume correctly, including complete partial files and expired Range requests.
- Native rollback restores pre-update settings and database contents, and startup recovers interrupted transactions before loading the application.
- Restarted applications and updater helpers start with independent PyInstaller runtime settings.

### Changed
- This release is a required setup-only bridge. Subsequent native archives require updater 2.5.2, protecting users who skip this release.
- Windows builds now have updater regressions, frozen-helper checks, and a previous-release setup upgrade and uninstall gate.

## [2.5.1] - 2026-09-04

### Changed
- **Windows recovery update is setup-only** - The 2.5.1 release omits the Windows native-update archive so affected 2.4.x installations go straight to the verified per-user setup package. Existing installations skip the fresh-install wizard pages and keep settings, history, recordings, components, and model caches.

### Fixed
- **A stale Windows version registration no longer blocks native updates** - The updater still binds the per-user registration to the running install path, registered uninstaller, and updater helper, but treats a parseable `DisplayVersion` mismatch as repairable metadata instead of rejecting the update. A successful update rewrites the registration to the new version; rollback restores its prior value.

## [2.5.0] - 2026-09-03

### Added
- **Settings → General → Font size** - Small, Default, Large, and Extra large scale text in OpenWhisper windows and dialogs immediately. The main window's title bar grows when a larger size needs the room, so the File / View / Help menu stays visible. The live transcription overlay keeps its own size under Recording.
- **Upload several files at once** - Upload File accepts a whole drop or multi-select of audio files. Two or more become a queue on the file card: one row per file with its size, duration, and state, Up / Down to reorder, Remove, Add files, and a "How these files relate" preset that steers the AI cleanup. Separate recordings (the default) cleans each file on its own and saves one History entry per file; Parts of one recording, in order joins the raw transcripts and cleans them as one, telling the model to smooth the seams and drop overlap, with one History entry named after the set; Custom opens a dialog for a free-text description of the files plus a combine-or-not choice, remembered for next time. Files run one after another with the bar now showing real progress, a "File 2 of 3" label, and a Stop button that keeps the files already finished. The stitched cleanup gets a longer request timeout, and if it still fails the raw text is shown and the status line says so. A single file behaves exactly as before, except that reading its details no longer freezes the window.
- **Auto-paste restores the clipboard** - Dictation now snapshots every Qt-visible clipboard format before temporarily placing a transcript there, restores non-blank content after the paste, and leaves the transcript in place when the clipboard started blank. A per-paste ownership marker prevents delayed restoration from overwriting a newer copy made by the user or another app.
- **macOS Apple Silicon DMG (unnotarized preview)** - Releases can ship `OpenWhisper-<version>-macos-arm64.dmg` beside the Windows and Linux packages. A Darwin `BUNDLE` wraps the shared PyInstaller freeze as `OpenWhisper.app` (`tech.fiorilabs.openwhisper`, macOS 14+), with microphone and system-audio usage strings, an `iconutil` ICNS under `build/macos/`, ad-hoc code signing by default, Mach-O arm64 and linkage audits, and a drag-to-Applications UDZO DMG. CI builds it on `macos-14`; Gatekeeper requires **Privacy & Security → Open Anyway** on first launch. Not notarized; Intel Macs and Developer ID signing are out of scope for this path. In-app updates stay notify-only.
- **Arch Linux package** - Releases can now ship `OpenWhisper-<version>-linux-x86_64.pkg.tar.zst` beside the Debian package. The same Ubuntu 22.04 freeze is wrapped for pacman, `libstdc++` / `libgcc_s` stay with the host OS so Arch mesa can load, and CI smokes install / self-test / remove on `archlinux:latest`.
- **Linux Meeting Mode capture path (implementation)** - Linux x86_64/aarch64 can capture the default PulseAudio / PipeWire-Pulse output monitor after a versioned preview acknowledgement. Missing prerequisites open a per-meeting remediation dialog with copyable setup commands, a local guide, retry detection, and an explicit microphone-only choice that is never persisted. Public promotion remains gated until the hardware release matrix is attested.
- **Linux Meeting Intelligence Agent component** - Downloads offers a self-contained Pi sidecar on Linux x86_64 and aarch64: the official pinned Node runtime plus the platform-neutral `bundle.cjs`, with exact installed sizes and SHA-256 verification. GPU Acceleration remains Windows-only; Linux GPU users still use `requirements-gpu.txt`.
- **Upload File transcripts render as Markdown, with a reading window** - The transcript box on Upload File now formats what it shows: the per-file headings a multi-file job produces, plus bold, italics, lists, quotes, code, links, and tables when the cleanup model uses them. Copy still puts the Markdown source on the clipboard. A new button in the box's top-right corner opens the transcript in its own resizable window, laid out as a centered reading column with larger type and roomier line spacing, a Fixed / Raw switch when both exist, text-size controls (Ctrl + / Ctrl -, Ctrl+wheel, Ctrl+0 to reset), and Copy. The window follows the tab: a new result replaces what it shows, and it keeps its size and text size for the session.
- **Batch navigation in the transcript viewer** - A multi-file result with at least two completed transcripts adds Overview and numbered transcript tabs to the reading window. Each transcript tab retains its own Fixed / Raw versions and Copy acts on the selected tab. An AI Output tab appears when AI cleanup produced the result; failed or unfinished files do not get empty tabs.

### Changed
- **Learned rules explains why it is locked** - When AI cleanup is off, Settings → Learned rules shows a notice that teaching and editing stay locked until Clean up transcripts with AI is on, with a link that opens that Cleanup toggle.
- **Every Settings page uses the same tile design** - Cleanup, Learned rules, Meeting intelligence, API keys, and Advanced now match General, Recording, and the other redesigned destinations: one rounded tile per setting with an icon, a title, and its explanation, grouped under uppercase captions. The bare checkboxes, the purple model summary cards, and the Learned rules banner are gone; the text model summary now carries the Thinking level control, the cleanup prompt has its own tile with the editor buttons, the API key form is split into a Credential tile and a New key tile, and Developer mode and the Hugging Face policy are tiles with their explanations attached.
- **Downloads window matches Model Manager** - Model and component rows, the search and filter controls, and the toolbar buttons use the same slate surfaces and borders as the Settings tiles instead of the older translucent grey, the Components section gets a caption of its own, and the batch download button sits at toolbar height.
- **Settings pages no longer sit in a grey box** - Every Settings section (and Model Manager page) now shares the dialog's dark surface instead of painting a lighter rectangle behind its cards.
- **Number steppers show real up/down chevrons** - Settings fields such as Number to keep, Preview font size, and Dashboard port use a stacked chevron rail instead of the two-border corner marks that did not read as increase/decrease.
- **Upload File results stay in the window** - Transcribing an uploaded file no longer copies the result to the clipboard or pastes it into the focused window; auto-paste and copy-to-clipboard now apply to Quick Record and hotkey dictation only. In a multi-file queue each finished row gains its own Copy button for just that file's transcript (available as soon as that file finishes, while the rest are still running), and the card's Copy button becomes Copy all. Rows of a stitched job have no per-file button, since there is one transcript.
- **Upload File has no status line** - The centered status text under the file card is gone. The drop zone says why a file bounced back (unreadable, nothing droppable), the queue header notes what the last drop left out or what still needs removing, and the progress panel carries the runtime's messages while a job runs.
- **Fixed / Raw switch sits inside the transcript box** - On Quick Record and Upload File the two buttons are now a small segmented switch in the top-left corner of the transcript pane instead of a row floating above it, and the pane gives up most of its top padding while the switch is up.
- **Upload File reports progress inside the window** - A file dropped onto Upload File no longer pops the floating waveform overlay at the cursor while it is processed. The file card swaps its action row for an inline progress panel: the current stage, an elapsed clock, a sweeping bar that fills on completion, and a Prepare / Transcribe / Clean up stepper (the third step only when AI cleanup is on). Large-file splitting and the runtime's status messages report there too, and the result holds for a moment before the Copy and Transcribe buttons return, with the transcription time and realtime factor decoding into place between them, character by character, in place of the stats strip Quick Record uses. Hotkey dictation keeps the overlay.
- **Upload File card redesigned** - The loaded file shows as an icon tile, an eliding name, and a row of chips for size, duration, sample rate (`44.1 kHz`), channels, and whether it runs in one pass or in chunks. Remove is a quiet text button in the card's corner instead of a full-width button, Copy is compact, and Transcribe is the one prominent action. The card is a painted surface with a divider above its footer; the drop zone gained a matching icon tile in place of the emoji.
- **Settings pages are laid out as tiles** - General, Recording, Meeting intelligence, After the meeting, and Dashboard now present each option as a rounded card with an icon, a title, and a visible description in place of a tooltip, grouped under short captions. Toggle tiles switch when clicked anywhere and carry a blue tint while on; value tiles hold their combo or spin box, and dependent controls such as the knowledge-folder path, the preview font size, and the network-sharing warning live inside the tile that owns them so they dim together.

### Fixed
- **Dashboard port no longer clips "Automatic"** - The stacked chevron rail on number fields is now reserved in the spin box size, so the special Automatic label on Settings → Dashboard stays fully visible.
- **Interrupted Meeting Mode audio recovers on Windows** - Recovery now flushes a reconstructed WAV through a Windows-compatible writable descriptor before atomically publishing it. The previous read-only descriptor made Windows reject the durability flush and leave the recoverable PCM tail stranded.

### Removed
- **Unwired caret paste indicator implementation** - Removed the unused overlay code that was never connected to the pending-paste lifecycle; the historical 1.0.0 release note remains intact.

## [2.4.9] - 2026-08-29

### Added
- **Native Linux installer** - Releases can now ship `OpenWhisper-<version>-linux-amd64.deb` beside the Windows setup and update archive. A shared platform-aware PyInstaller spec freezes the app; the Linux builder installs it under `/usr/lib/openwhisper`, adds `openwhisper`/`ow` commands, a validated desktop entry and PNG icon, declares the Qt/audio dependencies, records the bundle's actual glibc floor, checks every ELF with `ldd`, and runs a frozen import self-test. The release workflow builds Windows and Ubuntu 22.04 in parallel and can upload all artifacts plus checksums to an existing draft release.

### Fixed
- **Linux package integration handles desktops without a tray** - OpenWhisper now detects whether the current desktop actually provides a system tray. Tray-only controls are disabled when it does not, close exits instead of hiding an unrecoverable window, and the installed desktop-file identity is registered with Qt. Frozen Linux builds are labeled “Linux package” and no longer show the size of the Windows setup executable in update prompts.
- **Linux Secret Service is included** - `SecretStorage` and the explicit keyring backend are now installed and collected so packaged/source Linux users can save API keys in GNOME Keyring or another Secret Service provider.

## [2.4.8] - 2026-08-29

### Changed
- **Quick settings show five values where they used to show one** - The Transcription Engine card on Quick Record and Upload File now lays Backend, Model, Device, and Quant across one row, with the resolved engine on a footer line beside the AI cleanup toggle and the Model Manager link. The card's title, its centering, and its collapse toggle are gone, so it costs 106px instead of 146px and nothing is hidden behind a chevron. Fields are recessed against the card rather than filled in the same color as it, which is what previously left them readable only by their 1px border. Selecting an API backend hides Model, Device, and Quant instead of dimming them.
- **The engine reports whether it is actually usable** - A status dot sits in the Backend field and on the resolved line: green once the engine has loaded, amber when it cannot be used (a model that is not downloaded, the case the indicator exists for), and neutral before anything has loaded or on an API backend, where there is no local engine to report on. The readiness is read from the backend rather than inferred from the text beside it.

### Added
- **History export** - The History sidebar header can dump one, some, or all transcriptions the same way Past Meetings does. A dialog picks Markdown, plain transcript, or JSON; whether to include the cleaned and raw text; an optional start-date range or saved-audio filter; and one combined file or one file per transcription.
- **Push-and-hold recording** - Settings → Hotkeys has a recording activation mode. **Toggle** keeps the existing press-to-start, press-again-to-stop behavior; **Push and hold** records only while the record hotkey is held, stopping and transcribing on release. Holds shorter than 250 ms are canceled quietly instead of sending post-roll silence through transcription. Works on all platforms: the Windows `keyboard` hook now dispatches key-up for the record hotkey (and suppresses its release to match its suppressed press), Linux/pynput gained release dispatch, and macOS Carbon hotkeys additionally register `kEventHotKeyReleased`. Switching modes applies immediately without re-registering hotkeys.

## [2.4.7] - 2026-08-28

### Changed
- **Dual artifacts resume** - Both `OpenWhisper-Setup-<version>.exe` and `OpenWhisper-<version>-win64.tar.xz` are published again. 2.4.6 stopped the updater from inheriting the install directory as its working directory, and that build is now the one installs update *from*, so this is the first release whose native path actually runs the fixed handoff.

### Added
- **API keys can be entered in Settings** - A new Settings → API keys destination takes OpenAI, OpenRouter, and custom-endpoint keys and stores them in the operating system's credential manager (Windows Credential Manager, macOS Keychain, or Secret Service on Linux) under "OpenWhisper". Keys never enter `openwhisper_settings.json` or the log; the page shows only the last four characters, the field uses password echo, and a Test button verifies a key with one authenticated request before it is relied on. A saved key takes precedence over the same variable in the environment or `.env`, both of which keep working as fallbacks. When no OS store is available, saving is disabled rather than falling back to a file.

## [2.4.6] - 2026-08-28

### Changed
- **Published as setup-only** - This release attaches no `OpenWhisper-<version>-win64.tar.xz`. The code that starts the updater and the updater it starts both come out of the install being updated *from*, so 2.4.4 and 2.4.5 would run their own broken handoff on the way to this fix. Dual artifacts resume in the next release, after that path has been soaked against a local feed instead of on users.

### Added
- **The update path can be tested before it ships** - `OPENWHISPER_UPDATE_FEED_URL` points the update check at a stand-in for GitHub's `/releases/latest`, and `scripts/serve_update_feed.py` serves a built release from `installer\Output` on localhost with the same asset names, sizes, and `sha256:` digests. Assets must come from the feed's own origin; digests and manifests are verified exactly as they are for GitHub. Every native-update fix so far — 2.4.2, 2.4.4, and this one — shipped without a single native update having been run, because nothing but the published latest release could be checked against. `docs/release-checklist.md` now has the soak procedure.

### Fixed
- **Every native update failed with "[WinError 32] The process cannot access the file"** - The updater inherited the app's working directory, and a shortcut starts OpenWhisper *in* the install directory. Windows holds a process's working directory open without delete sharing, so the updater's own presence inside `...\Programs\OpenWhisper` made the move-aside fail with a sharing violation on every one of 2.4.4's 240 retries — a lock held by the process doing the waiting is not transient. The updater then rolled back, reported "The update failed", and the relaunched old version repeated the same error in a second box. The app now starts the updater from the transaction directory, and a frozen updater started anywhere else restarts itself from the updates directory before it touches the install — a onefile PyInstaller build is two processes, and the bootloader parent keeps its launch directory whatever the child does, so changing directory alone would not have released it.
- **A failed update left its updater on disk for good** - The updater reports through a message box, and the copy of itself that deletes the transaction waits two minutes for it to exit before giving up; a box left open longer than that stranded the 9 MB helper and its journal under `updates\tx`. Startup only collected transaction directories with no journal, so these were never collected. It now also collects transactions whose journal has reached a terminal state.

## [2.4.5] - 2026-08-28

### Changed
- **Dual artifacts resume** - Both `OpenWhisper-Setup-<version>.exe` and `OpenWhisper-<version>-win64.tar.xz` are published again. 2.4.4's lock-retrying updater is now the version installs update *from*, so the native path is the first real test of the retrying commit.

### Added
- **Past Meetings can clear history the same way History does** - The Meeting Mode sidebar header now offers Clear history (keep recordings), Clear history + recordings, and Open meetings folder. Per-meeting Delete can keep the audio spool or remove it, with a Don't ask me again preference separate from dictation history.
- **Past Meetings export** - The sidebar header can dump one, some, or all past meetings. A dialog picks Markdown, plain transcript, or JSON; whether to include the transcript and meeting intelligence; an optional start-date range; and one combined file or one file per meeting.

## [2.4.4] - 2026-08-28

### Changed
- **Published as setup-only** - This release attaches no `OpenWhisper-<version>-win64.tar.xz`. The updater that commits an update is copied out of the install being updated *from*, so 2.4.2 and 2.4.3 would run their own lock-intolerant helper on the way to this fix and could fail the same way it does now. Dual artifacts resume in the next release, which is the first real test of the retrying commit.

### Added
- **The updater keeps a log** - `OpenWhisperUpdater.exe` runs windowless and used to report a whole update through a single message box, so "[WinError 32] The process cannot access the file" named no step and left nothing to read afterwards. It now writes `%LOCALAPPDATA%\OpenWhisper\updater.log` with each phase of the commit, every lock it waited on, and a traceback for anything it could not finish.

### Fixed
- **An update could fail one second after the app closed** - Committing an update moves the install directory aside and the new tree into its place, and a single sharing violation on either move failed the whole update: "The update failed: [WinError 32] The process cannot access the file because it is being used by another process." A process that has just exited keeps its image mapped for a moment, Error Reporting holds the image of one that crashed while it writes a 265 MB dump, and the antimalware scanner opens files it has never seen, such as a freshly extracted candidate tree. All three are transient, and the updater now waits out a lock for up to a minute on the moves, the hash checks, and the rollback restore instead of giving up on the first refusal.
- **Cleaning up after an update reported the update as failed** - The transaction is deleted by a copy of the updater, which cannot delete the executable the original is running from, and Windows returns access denied for the image of a process that is still up — including one held open by its own error dialog. The failed delete then raised its own "The update failed: [WinError 5] Access is denied: ...\tx\...\OpenWhisperUpdater.exe" box, a second and contradictory verdict on an update that had already been decided. Cleanup is now silent, retries a locked delete, and whatever survives is collected at next start.
- **A finished update left its installer behind** - The setup path launches the installer it downloaded and then exits, so nothing was left running to delete it, and `%LOCALAPPDATA%\OpenWhisper\updates` kept roughly 108 MB per update. Startup now collects downloads from attempts that are over, along with transaction directories that no journal claims any more — the roughly 17 MB of updater executables an interrupted cleanup leaves behind.

## [2.4.3] - 2026-08-28

### Changed
- **Dual artifacts resume** - Both `OpenWhisper-Setup-<version>.exe` and `OpenWhisper-<version>-win64.tar.xz` are published again. 2.4.2's handoff fix is now the version installs update *from*, so the native path is safe to offer, and 2.4.0 and 2.4.1 were never downloaded by anyone.

### Fixed
- **The app crashed on the way out** - `openwhisper.crash.log` had been collecting access violations at process exit. They happened after every cleanup path had run and the shutdown was logged, when interpreter finalization ran on top of Qt's teardown and the `keyboard` library's listener thread, which cannot be stopped. Nothing was ever lost to them, but the process now leaves on its own exit code the moment shutdown is complete.
- **"Launch OpenWhisper" at the end of setup crashed instead of starting** - Finishing the installer with the launch box checked showed "Failed to execute script 'app_qt' due to unhandled exception: 'NoneType' object has no attribute 'write'". Two faults stacked. Inno holds its setup mutex until its own process exits and the postinstall launch runs before that, so the startup gate mistook the ordinary post-install launch for a race with a native update; and the gate explained itself by writing to `sys.stderr`, which is `None` in a windowed PyInstaller build, so the exit raised instead of exiting. The gate now waits for setup to finish and then starts normally, and a launch it genuinely has to drop says why in a message box.

## [2.4.2] - 2026-08-27

### Changed
- **The update prompt reads like release notes, not raw Markdown** - The "what's new" section is rendered: headings, bullets, inline code, and links are formatted instead of being printed with their `###`, `-`, and backtick marks. Checksum sections and the Full Changelog footer are dropped, since a wrapped 64-character digest was most of the dialog. Long notes scroll inside a card that fades where the text is clipped, and short ones no longer sit in an oversized box.
- **The downloading state is a progress panel, not an empty window** - Downloading swaps the notes for a rounded animated bar that eases toward each reported value and sweeps while a phase reports no total, with the transferred size and percentage beneath it. The window resizes to what it is showing, so the title no longer floats above a field of empty background, and a failed download restores the notes and marks the reason in red.
- **Published as setup-only** - This release attaches no `OpenWhisper-<version>-win64.tar.xz`, which routes every 2.4.0 and 2.4.1 install through the setup exe. The code that performs a handoff lives in the version being updated *from*, so those builds cannot reach this fix through the native path — they would hang on the way to it. Dual artifacts resume in the next release.

### Fixed
- **In-app update hung after "100%" with no way out** - Qt 6's `QApplication.quit()` is only a request: it asks every window to close first and abandons the quit if one refuses. The still-open update dialog declined (it refuses to close while busy) and minimize-to-tray would have declined for the main window, so the app stayed running after launching `OpenWhisperUpdater.exe`. The helper waited two minutes for a process that was never going to exit and then reported "Timed out waiting for OpenWhisper to exit.; rollback failed", leaving a prepared candidate tree on disk. The handoff now exits unconditionally, a watchdog ends the process if shutdown stalls anyway, and the same veto no longer blocks the tray's Exit.
- **Setup could not install over a running app** - `CloseApplications=yes` only asks Restart Manager to close applications politely, and the app answers a close request by minimizing to tray, so setup ended at "Setup was unable to automatically close all applications". Setup now force-closes the app before replacing the first file, which is what lets it install over a 2.4.0 or 2.4.1 that has already failed to quit.
- **The updater abandoned an update over an app that would not close** - The helper waited for the old process, gave up, and left the install on the old version. It now force-closes a parent it has verified by image path and creation time, and only reports a failure if that does not work.
- **Canceling an update could leave the dialog with no working button** - Cancel disabled itself and the window close did nothing while the worker was busy, so a cancel that arrived after the worker's last checkpoint left "Canceling the update…" on screen forever. Cancel now turns into Close, a cancel during the verify / preserve tail of preparation actually stops the update, and the dialog stops offering Cancel once the updater has taken over.
- **A failed handoff reported an alarming rollback failure** - An update that never renamed a directory has nothing to roll back, but the helper still demanded the application lock and then reported that rollback had failed. It now reports only that OpenWhisper did not close, leaves the install untouched, and deletes the candidate tree, archive, and transaction it created instead of leaving roughly a gigabyte behind per attempt.

## [2.4.1] - 2026-08-27

### Changed
- **Text model choices save themselves** - Model Manager's text cleanup and meeting intelligence destinations no longer have an "Active now" tile and a Use This Model button. Picking a model from the catalog (or typing a model id and pressing Enter) assigns it right away, and a small **Active** badge inside the model dropdown marks the assignment. A leftover search fragment is not a choice: it rewinds when focus leaves the field.
- **Model search ranks fuzzy matches** - Downloads rows and searchable model dropdowns score approximate queries (spaces, punctuation, multi-token, subsequence) instead of requiring an exact substring, and highlight the best match. Enter activates that highlight.

### Fixed
- **Text model search missed hyphenated ids** - Typing ``gemini 3.7`` in Model Manager's text cleanup or meeting intelligence picker hid ``gemini-3.7`` because the filter required an exact substring. Search now ignores spaces and punctuation, so a spaced query still finds the catalog id.

## [2.4.0] - 2026-08-26

### Added
- **Native in-app updates** - Help → Check for Updates on a per-user Windows install downloads a verified `OpenWhisper-<version>-win64.tar.xz`, prepares it with Qt progress, then hands off to a windowless `OpenWhisperUpdater.exe`. The helper swaps the install directory atomically, waits for the new app to become ready, updates Add/Remove Programs version metadata, and rolls back if startup fails. The Inno wizard is no longer shown on that path.
- **Updater helper and update archive** - The installer build freezes `OpenWhisperUpdater.exe` into the app bundle and publishes both `OpenWhisper-Setup-<version>.exe` and `OpenWhisper-<version>-win64.tar.xz` from the same dist tree. See `docs/release-checklist.md`.

### Changed
- **Setup exe is a fallback** - Elevated / Program Files installs, missing helper or archive, and native preparation failures still use the verified Inno setup. Source and git checkouts stay notify-only. Cancel remains available until the helper starts.

### Fixed
- **Update launch treated a failed start as success** - `QProcess.startDetached` returns `(ok, pid)` in PyQt6; the updater now checks the boolean instead of the always-truthy tuple before quitting.

## [2.3.3] - 2026-08-25

### Changed
- **Settings navigation is easier to scan** - The Settings window now uses a destination rail with summaries for General, Audio, Hotkeys, Cleanup, Meeting, and Advanced, while keeping one reusable window open instead of rebuilding the dialog on every visit
- **Hotkeys are configured inside Settings** - The separate hotkey popup is replaced by a dedicated Settings destination with inline shortcut capture, conflict validation, reset controls, and the existing platform-specific defaults

## [2.3.2] - 2026-08-24

### Added
- **Component details popup** - Clicking a Downloads component tile opens a profile for that add-on (what it is, requirements, payload, sizes, license, best-for, and tradeoffs) with outbound links to the original project and the download source — NVIDIA / PyPI for GPU Acceleration, [pi.dev](https://pi.dev) / Node.js for the Meeting Intelligence Agent — matching the per-model inspector above the strip
- **Past meeting preview, copy, and delete** - Sidebar cards show a short transcript excerpt (or the topic when there is no excerpt). Right-click a card to Copy transcript or Delete. File → Downloads… opens the Downloads window from the main menu

### Fixed
- **Keep for later came back as a crash leftover** - Deferred leftover cards now persist ``card_deferred``, and startup recovery skips those sessions, so a Done / Keep for later meeting is not offered as an interrupted session again
- **Startup held the splash until Whisper loaded** - The local backend is constructed without loading the model. The splash dismisses and the main window appears first; model load, Hugging Face consent, and meeting recovery run after the UI is ready

### Changed
- **Meeting leftover card identity** - Centered title, tighter spacing, and a divider above the checklist
- **Loading splash can be dragged** - The frameless splash follows a click-and-drag so it is not stuck in the screen center

## [2.3.1] - 2026-08-23

### Fixed
- **Whisper model downloads crashed on every new-user path** - Hugging Face's parallel ``snapshot_download`` calls ``tqdm_class.get_lock()``. The custom progress bar was a duck-typed stub, so Downloads of ``tiny`` / ``base`` died with ``_CallbackTqdm has no attribute get_lock``. The bar now subclasses faster-whisper's real tqdm and still reports bytes to the UI
- **Meeting Intelligence Agent asked for a restart after a successful install** - Activation treated every component as a CUDA ``bin/`` tree. The Pi payload is a flat ``node.exe`` + ``bundle.cjs`` extract, so same-session enable logged ``Its library folder is missing`` and showed "Restart OpenWhisper to enable this component." Non-DLL components now activate from the completed install
- **Qt ICU DLLs were not in the Windows installer** - ``Qt6Core`` 6.11 imports ``icuuc.dll`` but the PyQt6 6.11 wheel does not ship ICU, so a clean launch can die in the Windows loader before Python starts. The freeze copies the Windows system ICU next to Qt6Core when the wheel has none, the installer build fails if ``icuuc.dll`` is still missing, and startup registers that folder (and System32) on the DLL search path
- **Meeting restore could fail with ``schema_version already exists``** - Two startup workers raced the lazy SQLite singleton on a missing database and both ran ``create_all``. First access is now locked, and the main thread initializes the database before those workers start
- **Check for Updates was silent on a GitHub 403** - Unauthenticated ``/releases/latest`` is 60 requests per hour. A rate-limit response now explains the limit, offers Open releases page on a manual check, and writes a status line on an automatic check instead of swallowing the error

## [2.3.0] - 2026-08-23

### Added
- **Meeting Intelligence Agent is installable** - Downloads now offers the Pi sidecar the same way it offers GPU Acceleration: official Node 22 LTS from nodejs.org plus the sidecar bundle from this GitHub release, both SHA-256 verified. After install, Model Manager enables the Pi agent core without a restart. Speaker Identification stays unpublished.

## [2.2.0] - 2026-08-23

### Added
- **First-visit Meeting Mode overview** - Opening Meeting Mode the first time shows a short popup covering what the mode is, the main features, and where to change settings (Settings → Meeting and Model Manager). Skip or Got it dismisses it permanently; Escape and the window close button do the same
- **Done on a finished leftover meeting card** - After insights complete (or cloud stays off), Meeting Mode shows Done next to Open dashboard. The meeting is already in Past Meetings; Done hides the leftover card and returns the tab to idle. Start Meeting, demo, tray, and hotkey file that leftover away the same way before a new session starts
- **Batch model downloads** - The Downloads window gains multi-model selection: every not-yet-downloaded row has a checkbox, with Select all / Clear actions and a running "N selected · ~size" total. **Download selected** or **Download all…** opens a confirmation listing each model's estimated size, the total, and the destination folder before anything starts. The confirmed queue downloads one model at a time with a **Stop after current** control, per-row Queued badges, and "Downloading model 2 of 5" progress in the message line
- **In-app updater** - Help → Check for Updates compares `_version.py` to the latest GitHub release. Windows installer copies can download the verified setup exe and relaunch Inno; source and git checkouts are notified only. Automatic checks and notifications are on by default and can be turned off in Settings → General or on the first update prompt (Don't notify me again / Don't check automatically). Nothing is hosted on the project website.
- **Downloads is its own window** - The sixteen-row Whisper catalog, its search / status / sort filters, the optional components, and the per-model technical profile moved out of Model Manager into a Downloads window, opened from the rail footer or from Manage downloads next to any local model field. Selecting a row shows that model's profile — origin, repository, maintainer, parameters, published speed, memory guidance, download size, license, best-for, and tradeoffs — in a side inspector, replacing the separate Model Details dialog. The window is non-modal, so a multi-gigabyte download never locks you out of recording
- **Named OpenAI-compatible text endpoints** - Model Manager can add any number of named chat-completions profiles (LM Studio, vLLM, Ollama `/v1`, LiteLLM, or a private gateway) alongside built-in OpenAI and OpenRouter. Cleanup and Meeting Mode keep independent profile/model selections. API keys stay in environment variables or `.env`; a blank variable means an auth-free local server. Meetings store a non-secret connection snapshot so retries still work after a profile is renamed or deleted
- **Keep incomplete meeting insights for later** - When final cloud insights are interrupted or fail, Meeting Mode offers Keep for later and Start new meeting instead of leaving an unexplained leftover card next to Start Meeting. The meeting, transcript, and audio stay in Past Meetings; a Saved for later pill marks the deferred session in the Qt sidebar and the web history list until that meeting is opened again
- **Retry any failed post-meeting step** - The Meeting Mode checklist now offers Retry on failed rows and Run again on completed optional steps, plus a footer Retry failed steps control when anything failed — even if insights otherwise look complete. Audio re-transcription, speaker labels, transcript cleanup, and summary can all be retried after End or after an app restart without losing the recording, transcript, or human edits
- **Live host-only Pi activity strip** - The meeting dashboard shows what the agent is doing (thinking, writing, tools) as it happens, for every pass — cards, notes, polish, and consolidation. Ticks arrive on the existing WebSocket as ``agent_activity`` (not SSE), carry labels only, and are never sent to guests
- **Selectable post-meeting report views** - After a meeting ends, the dashboard offers Ribbon, Brief, and Signal views of the same meeting document. Settings checkboxes choose which views to show; only Ribbon trims the final consolidation prompt (timeline beats and polished minutes). The enabled set is stored on the meeting so History shows the tabs that session was recorded with
- **AI note taker** - Meeting Mode's dashboard gains a dedicated "Meeting Notes" section: a note-taker agent pass runs alongside the card checkpoints and writes flowing, timestamped, evidence-linked minutes blocks (short heading, prose body, meeting-clock stamp) that accumulate live on an auto-following notes page. Works with both agent cores (direct and Pi sidecar); tool calls are structurally gated to the notes card on both sides of the bridge. Every block is a first-class card item — participants can edit, confirm, pin, remove, and host-undo them, human edits stay protected from agent rewrites, and the final consolidation pass reconciles the page against the complete final recording (fixing blocks that later discussion superseded or clarified, and rebuilding the page after a transcript re-decode). Notes export to Markdown and appear in the fallback archive view
- **Meeting finalization status** - After capture ends, Meeting Mode keeps a persistent finalization result (running / completed / disabled / unavailable / failed) in the desktop tab and browser dashboard. The microphone and other tabs unlock once the transcript is durable; Open Dashboard stays available while optional cloud consolidation finishes or reports a non-modal outcome. No fabricated percent progress — running is indeterminate only
- **Meeting Mode** - Capture system audio and microphone with durable live ASR, crash recovery, recording playback, and a browser dashboard other participants can join over the LAN. Optional cloud intelligence tracks evidence-linked topics, summaries, key points, decisions, action items, risks, and questions. Finished sessions support full transcript history/search, audit and host undo, re-run insights, rename/delete, playback, and Markdown/JSON/plain-text export. The unpublished Meeting Intelligence Agent and Speaker Identification payloads are gated out of the component UI; the shipped Direct agent and Me/Others channel labels remain fully usable without them
- **Meeting spoken-language setting** - Meetings can keep automatic detection or pin a known language, avoiding repeated detection work and giving strongly accented or short speech an explicit fallback
- **Reproducible real-meeting ASR benchmark** - A resumable harness runs the production chunking and persistence paths against ten naturally occurring AMI meetings with manual references, strict time-constrained WER, overlap diagnostics, runtime factor, and an explicit release-quality gate

### Fixed
- **Help → About crashed** - `config.VERSION` is restored from `_version.py`, so the About dialog shows the app version again instead of raising `AttributeError`
- **Meeting Mode's post-meeting buttons all looked the same** - Up to five actions sat in two equal-width rows of identical grey buttons, so Retry, Open dashboard, Keep for later, and Start new meeting competed for the same emphasis and ran together. The card now ends in a two-tier footer: Open dashboard / Open report / Re-run speakers as quiet links, then a right-aligned decision row where Retry failed steps is the blue primary and Done is green. Empty tiers collapse instead of leaving a gap. Start Meeting and End also get their intended green and red back — the meeting-specific object names had been silently replacing the ones that carry those colors
- **Leftover text-model ids after a missing custom endpoint** - Deleting a named chat endpoint, or a settings file that still pointed at a vanished ``custom_…`` profile, used to keep the old model string (``other-local`` showed up on OpenAI and OpenRouter and then failed at the API). Cleanup and Meeting intelligence now treat last-chosen as a pair: if the provider is gone or the model is blank, both fall back to OpenRouter · ``openrouter/free``
- **Model rows ended short of the filters above them** - The scrolled model list reserved no room for its scroll bar, so every row's right edge stopped short of the search and sort row. The Downloads list now measures its own scroll bar and keeps the filters on that same right edge, including when a filter result no longer needs the bar. Model rows also stop widening the window: the secondary line under each name elides instead of reporting its full text as a minimum width, and the window's floor is the width the widest row actually needs. Settings tabs are inset by the same amount on both ends so they stay centered
- **The meeting dashboard scrolled itself away** - Growing notes, sticky side rails, and ``scrollIntoView`` on evidence all moved the window scroll, so the header (Pause / End / Cloud insights) slid off screen and live updates kept yanking the page back. The chrome now stays outside the page scroller, citation jumps stay inside the conversation rail, and the notes page only follows new blocks after you scroll down to read them
- **Live meeting checkpoints could time out while queued behind a slow model turn** - Cards, notes, and polish used a hard 60-second host wait that started when the RPC was written, not when the sidecar began the turn. A single slow DeepSeek pass then left orphaned work on the serialized sidecar chain, so the next two requests timed out in seconds and three host-side failures marked intelligence offline. Live waits are now progress-aware (180-second per-request silence, 300-second hard cap), a stall cancels that exact request before the next one is sent, and a late sidecar reply is logged as a correlated drop instead of accepted as success. The dashboard shows one live intelligence-offline warning, with the backend reason as secondary detail.
- **Final cloud insights could time out while the model was still working** - DeepSeek V4 Flash regularly spends 2–3 minutes thinking before the first tool call (138s and 178s successes against a 180s budget). The sidecar now requests OpenRouter reasoning tokens (``reasoning: true`` + ``thinkingFormat: openrouter``) and forwards Pi's documented ``session.subscribe`` events (including ``thinking_delta``) so a stall timer resets while the turn is alive, with a 15-minute hard wall. A healthy sidecar is no longer restarted on timeout.
- **Meeting Mode finalization checklist was crushed into overlapping rows** - The window kept its compact minimum height while the finalization card grew step rows and summary stats, so the checklist was handed less height than its text needs. Two causes: the window never asked for the extra room, and word-wrapped labels report a size hint for a guessed width, so Qt paid for the mismatch out of a sibling widget's height. Wrapped labels now report the height their text actually occupies, and the window raises its floor to fit the Meeting Mode page while that tab is selected, returning the borrowed height when the card clears. Step rows also get horizontal padding, so the status column no longer sits against the list border
- **Meeting Mode** - Agent ops whose evidence ids fail exact-match validation are no longer lost wholesale. Flash-class models sometimes reconstruct the 23-hex-character segment ids from memory instead of copying them (observed losing 28 of 29 consolidation ops in one benchmark run); both agent cores now repair a truncated or typo'd id to its unique citable match before validation, while invented ids still reject honestly. The system prompt also asks for small `patch_state` batches after repeated malformed-JSON tool calls on giant batches
- **Meeting Mode** - The offline re-decode no longer discards the live meeting's dashboard. Evidence anchors on *all* card items (proposed ones included) are remapped onto the new transcript via interval overlap, and only proposed items whose anchors all died are stripped — so the final consolidation pass reconciles grounded live content instead of rebuilding cards from scratch, which the product-package benchmark showed hallucinated names and counts. Note blocks also keep their heading and meeting-clock stamp when the note taker re-sends partial data on an update
- **Meeting Mode** - A malformed agent tool call now gets instructive feedback (re-emit as valid JSON, split long batches) instead of a bare parser error, so a large consolidation batch is recovered rather than dropped
- **Short live chunks lost linguistic context** - Each meeting channel now carries a bounded 50-word durable transcript prompt into its next Whisper decode. Across 8.16 hours of difficult natural meetings this improved strict tcWER on all ten, from 31.52% to 28.86% micro-average, with no throughput penalty
- **Rolling transcript revision could progressively erase words** - A revision window that bisected a long Whisper segment replaced the whole stored row with only its trailing suffix. Mutable windows now align to persisted segment boundaries; automatic rolling rewrites remain disabled because corpus evaluation also found meeting-dependent accuracy regressions
- **Meeting transcription could be marked complete before its segments were durable** - Segment persistence and chunk completion now commit atomically with stable retry-safe IDs. Failed or interrupted drains remain recoverable and never run final consolidation over an incomplete transcript
- **Meeting state could be broadcast before SQLite accepted it** - State patches now use persistence-first copy-on-write semantics; a failed transaction rejects the operation without advancing sequence numbers, mutating live state, or notifying clients
- **Meeting history silently truncated long transcripts** - Live and historical transcript reads now use deterministic keyset pagination, evidence links can hydrate individual scoped segments, and search opens the complete stored meeting
- **Meeting links could not be revoked** - Hosts can regenerate both capability links; old REST tokens stop working immediately and existing WebSockets are disconnected for re-authentication
- **Capture loss looked like silence forever** - A per-channel watchdog restarts failed streams and follows default microphone/system-audio changes without interrupting the healthy channel, while persisting a visible degradation status
- **Meeting deletion could orphan either database rows or recordings** - Spools are tombstoned before database deletion, restored on transaction failure, and purged only after the database commit succeeds
- **Recording Start no longer fakes success** - Opening the microphone now happens before the UI enters Recording. A missing device fails Start with a readable error and never enables Stop for a session that did not open
- **Empty transcriptions no longer claim Pasted or write History** - Zero-character / VAD-stripped results show "No speech detected (empty after VAD)" in the pane, keep measured stats, and skip clipboard, paste, and History
- **Clipboard status is truthful** - Copy uses the Qt clipboard. Paste and "Ready (Pasted)" only happen after the write succeeds. Upload File has an explicit Copy button for non-empty results
- **File-transcribe stats show the real duration** - Upload File preview duration is carried into the stats row and History, formatted as `3.7s` instead of a truncated `3s`
- **History timestamps use the local timezone** - New rows store aware UTC and display with `astimezone()`. History rows also show the uploaded filename (or "Empty transcript")
- **Enabling streaming consents for tiny.en first** - Preview warmup no longer calls `transcribe` on a missing model. Model downloads report percent/bytes, including when Model Manager is closed
- **Saving Settings no longer overwrites a completed-transcription status**
- **Short screens keep the footer reachable** - Geometry restore and transcript expand clamp to the available screen so Model Manager / Quit stay visible at 1280×800. Settings → General no longer overlaps labels and spin boxes. Idle Stop/Cancel look unavailable
- **Fresh Linux installs fail with the package command** - Missing `libEGL.so.1` and the other documented Qt/audio libraries print the matching apt/dnf/pacman line instead of a raw ImportError

### Changed
- **Meeting Mode idle platform copy is a tooltip** - The WASAPI / ScreenCaptureKit sentence moves onto the grey subtitle tooltip. The orange warning line stays only on unsupported OS (Linux / old macOS)
- **Text models default to OpenRouter Free** - A fresh install, or any unusable last-chosen pair, now assigns OpenRouter · ``openrouter/free`` for on-demand cleanup and meeting intelligence. A still-valid last choice (including OpenAI, a custom endpoint, or DeepSeek) is kept. The OpenAI picker draft is still ``gpt-4o-mini``
- **Meeting dashboard confirms stay in-theme** - Ending a meeting, regenerating links, and deleting a past meeting no longer use the browser's system ``confirm()`` dialog. Hosts get a soft paper card that matches the sage dashboard, with Escape and backdrop-click to dismiss
- **Meeting evidence chips show meeting-clock times** - Live cards, notes, questions, and the topic hero cite sources as ``4:12`` (hover for speaker and quote) instead of truncated ``sg_…`` ids. Long citation lists collapse behind ``+N more``
- **Model Manager is organized by what you assign** - A left rail lists the five things the app picks a model for — on-demand voice and text cleanup, meeting voice and intelligence, and the shared Whisper runtime — and shows each one's current value under its name, so the whole configuration is readable without navigating. Every destination fits the window: nothing in the manager scrolls. Meeting spoken language, agent core, and speaker identification moved out of Settings → Meeting so the manager is the single owner of every meeting model choice. Settings → Cleanup and Settings → Meeting keep behavior, prompts, and dashboard controls, with a read-only recap and a link back to the manager
- **Meeting Mode desktop tab drops the completed-insights recap** - After finalization succeeds, the desktop card keeps the checklist and Open dashboard control. The stats-summary line and the Segments / Words / Key Points / Decisions / Action Items row are gone; those counts still feed the dashboard banner and persisted meeting state
- **Meeting dashboard header owns report view, Download, and Copy guest link** - After a meeting ends, Ribbon / Brief / Signal is a header dropdown (left of Download) instead of an in-page tab bar. Download sits next to it; the guest URL field is gone and hosts copy the invite with a single header button. History still keeps the view switcher and Download on the selected meeting's report
- **Meeting dashboard uses a three-column workspace** - Conversation, the live summary or finished report (with the host-only Pi activity strip on top), and Captured sit side by side at about 20 / 60 / 20 on a wider shell. The header stays put while the workspace scrolls; the center column sets page length and the side rails stick and scroll if they outgrow it. Narrow viewports stack summary first, then conversation, then captured
- **Clipboard no longer depends on pyperclip / xclip** - Copy uses Qt on every platform

## [2.1.1] - 2026-08-05

### Fixed
- **GPU component required an app restart to take effect** - Installing *GPU Acceleration* from the Model Manager only registered the CUDA DLL directory at the next startup, so the running session kept transcribing on the CPU with no way to use what was just downloaded. A successful install is now activated in the running process — Windows resolves DLL names fresh on every load attempt, so registering the directory mid-session is sufficient — and the whisper engine reloads automatically, so the first transcription after the download already runs on the GPU. The "Restart OpenWhisper" message remains only for the rare case where in-session activation fails
- **Device setting kept claiming CUDA after a GPU→CPU fallback** - When a GPU load fell back to the CPU, the main-window Device combo and the persisted setting still read `cuda`/`auto` while transcription actually ran on the CPU. The setting now reverts to `cpu` and the inline combos refresh to match; installing the GPU component moves a `cpu` device back to `auto` automatically so the download immediately restores acceleration
- **Fallback message named the symptom but not the fix** - The status line said the app was using the CPU without saying what would bring the GPU back. It now gives cause-specific guidance: install *GPU Acceleration* under *Manage models* (missing CUDA libraries, Windows), install `requirements-gpu.txt` (Linux), or pick a smaller model / int8 quantization (GPU out of memory)
- **Stale "GPU unavailable, using CPU" note survived a successful GPU reload** - The fallback state was never cleared on reload, so even after the cause was fixed and the model loaded on the GPU, the device readout kept reporting the old failure. Every model load now starts from a clean slate

## [2.1.0] - 2026-08-02

### Added
- **Linux NVIDIA GPU Acceleration** - `pip install -r requirements-gpu.txt` now installs the CUDA libraries on Linux as well as Windows (previously every wheel was marked `sys_platform == "win32"`, so the command silently installed nothing). Because `LD_LIBRARY_PATH` is read by `ld.so` at process start and cannot be changed from inside a running process, the libraries are preloaded with `RTLD_GLOBAL` at startup so CTranslate2's `dlopen("libcublas.so.12")` resolves to the already-loaded object; `scripts/openwhisper` also exports `LD_LIBRARY_PATH`. Requires an NVIDIA driver providing CUDA 12 (>= 525); no CUDA Toolkit needed

### Changed
- **GPUs without float16 support now prefer int8 over float32** - Pascal and older cards support neither float16 compute type, so they fell back to float32 and the auto-selected turbo model exhausted VRAM. The GPU fallback order now tries `int8_float32` before `float32`. Measured on a 4 GB GTX 1050 Ti: peak VRAM went from 3957/4096 MiB **with an out-of-memory failure** to 1377 MiB with headroom, so turbo now runs on the GPU there, and cold start fell from ~113 s to ~27 s. Cards that support float16 never reach this fallback and are unaffected
- **GPU component more than halved: ~1.4 GB → ~633 MB download** (2.08 GB → 959 MB installed). CTranslate2 4.8 never loads cuDNN — it has no import-table entry and no `LoadLibrary`/`dlopen` name string for it on either platform, and a GPU transcription with cuDNN fully removed loads zero cuDNN modules — so the ~740 MB cuDNN wheel has been dropped from the payload. Existing installs keep working and are *offered* the slimmer update rather than forced onto it, with the row stating how much disk it frees

- **Component catalog now ships in the application instead of being fetched** - It was requested from the project website with the in-app copy as a fallback, but the site serves its SPA shell for unknown paths, so the remote branch never once succeeded: every session paid a wasted request and logged a warning for what was normal operation. `_BUILTIN_CATALOG` is now the catalog. Its entries point at PyPI, which needs no hosting and cannot rot — a published wheel's URL and bytes are immutable, and the pinned SHA-256 is verified before extraction. The Install action can no longer be blocked by an unreachable catalog

### Fixed
- **No install was ever offered an update** - Update detection was suppressed whenever the catalog fetch had failed, which was always, so nobody with the older payload was offered the cuDNN-free one and everyone kept ~1 GB of unused libraries on disk. Removing the fetch removed the condition; a shipped-version difference now reaches the user as a choice
- **Existing CUDA setups shown as missing** - Working system, pip-wheel, and older bundled CUDA installations are detected as `Available — Existing setup`; installer upgrades also keep bundle-owned NVIDIA DLL directories registered instead of silently falling back to CPU
- **Local transcription failed on every attempt when CUDA libraries were missing** - CTranslate2 reports a CUDA device from the driver alone and resolves cuBLAS lazily on the first encoder pass, so on a machine with a driver but no CUDA libraries (no GPU component on Windows, no `requirements-gpu.txt` on Linux) the GPU model loaded successfully and then raised `Library cublas64_12.dll is not found or cannot be loaded` on every transcription. The libraries are now probed before the app commits to the GPU — about 50 ms once, nothing afterwards — so such a machine loads on the CPU with the same model, logs why, and shows `GPU unavailable, using CPU` in the device display. A GPU load that fails despite the probe also falls back rather than leaving the backend unavailable
- **GPU capability probe gave order-dependent answers** - The check required `cudnn64_9.dll`, which the ctranslate2 wheel ships as a 266 KB stub in a directory it registers with `os.add_dll_directory` at import time. The probe therefore always passed after ctranslate2 was imported and always failed before it, so a working cuBLAS-only CUDA setup could be reported as no GPU at all
- **Component version strings could disagree** - The in-app catalog and `scripts/build_component.py` derived the payload version independently, so an installed component could look outdated for no reason. Both now read one shared `GPU_COMPONENT_VERSION` constant
- **Components section offered a Windows payload on Linux and macOS** - The section is now hidden where no component can be activated
- **Linux CUDA preload was never logged** - The startup summary looked up `sys.modules["app_qt"]`, but `python app_qt.py` registers the entry module as `__main__`, so neither the success nor the "no CUDA libraries" message ever appeared in a real launch. Found during Linux hardware verification
- **GPU out-of-memory reported as missing libraries** - A GPU load that failed for lack of VRAM told the user to install CUDA packages they already had, and the device display read `GPU unavailable` even though the GPU was found and working. The cause is now classified, with distinct advice for exhausted memory, absent libraries, and unrecognized failures
- **Remove button hidden on components with a pending update** - Updating is the user's choice, so removing the component outright stays available

## [2.0.0] - 2026-07-31

### Added
- **Windows Installer** - First binary distribution. `OpenWhisper-Setup-2.0.0.exe` installs per-user to `%LOCALAPPDATA%\Programs\OpenWhisper` with no admin rights and no UAC prompt; Start Menu, optional desktop, and optional sign-in-startup shortcuts; proper Add/Remove Programs registration. Built with PyInstaller (onedir) plus Inno Setup via `scripts\build_installer.ps1`. Not yet code-signed, so SmartScreen warns on first run
- **Downloadable Components** - Optional add-ons are fetched on demand instead of shipping in the installer, keeping the download near 135 MB rather than over 1 GB. **GPU Acceleration** (NVIDIA cuBLAS + cuDNN, ~2 GB) is the first component, installed from *Manage models → Components* with determinate progress, cancel, and removal. Downloads resume from a partial file, verify SHA-256 before use, and are committed with two atomic renames so an interruption leaves either the old install or the new one — never a mixture. Components live in `%LOCALAPPDATA%\OpenWhisper\components`, outside the install directory, so upgrading the app does not delete them
- **Application Icon** - A real multi-resolution icon (16-256 px) for the executable, taskbar, window, and system tray, rendered from the same microphone mark as the loading screen. Small sizes use a simplified solid glyph so the shape still reads at 16 px. Regenerate with `python scripts/generate_icon.py`
- **Project website** - [openwhisper.app](https://openwhisper.app/)
- **Model Technical Profiles** - Model Manager tiles now open bundled, offline technical profiles with model origin, practical guidance, specifications, limitations, and explicit links to the conversion and upstream model pages
- **Explicit Hugging Face Download Consent** - Model loading is now cache-first: cached models always load locally with zero network checks. A missing model triggers a consent dialog (Download once / Always allow / Cancel) governed by a three-value policy in Settings → Advanced (`ask`/`always`/`never`). The legacy fully-offline toggle migrates automatically (`true`→`never`, otherwise `ask`); `HF_HUB_OFFLINE=1` in the environment remains a hard override that disables downloads entirely
- **Fully Offline Setting** - Settings → Advanced toggle to skip HuggingFace Hub metadata checks on startup (same effect as `HF_HUB_OFFLINE=1`, without needing an environment variable); superseded in this cycle by the download-consent policy above
- **Cross-Platform Support** - macOS fork merged into a single codebase: Carbon global hotkeys, Accessibility trust handling for auto-paste, persistent overlay visibility, platform-specific default hotkeys
- **Minimize-to-Tray Hotkey** - `Ctrl+Alt+M` global shortcut
- **CLI Launchers** - `ow`/`openwhisper` commands with PATH installer scripts
- **Database-Backed History** - SQLite (SQLAlchemy) persistence replaces flat JSON history files, with one-time automatic migration
- **Faster Startup** - Startup profiling and lazy imports
- **Streaming Tiny-Model Option** - Dedicated tiny model for real-time streaming transcription
- **Collapsible UI Sections** - Collapsible transcription panel and section headers with smooth window resizing
- **Inline Local-Engine Controls** - Model/device/quantization controls in the main window with debounced engine reloads
- **Hotkey Watchdog** - Detects sleep/resume gaps and re-registers keyboard hooks automatically
- **History Search** - Debounced search box filtering transcription history by text or timestamp
- **`requirements-gpu.txt`** - Opt-in NVIDIA CUDA wheels (cuDNN 9, cuBLAS, CUDA 12 runtime) so GPU acceleration works without installing the CUDA Toolkit.

### Fixed
- **Cleanup model dropdown type-to-filter** - Settings → Cleanup → General model picker now filters its own dropdown as you type (case-insensitive substring match) instead of appending characters to the current model id with no filtering
- **GPU transcription "cublas64_12.dll is not found" on Windows** - CTranslate2 loads CUDA libraries via `LoadLibrary`, which consults `PATH`, but the DLL dirs were only registered with `os.add_dll_directory` (ignored by that loader). Startup now also prepends the NVIDIA wheel `bin` dirs to `PATH`.
- **GPU never auto-detected** - Hardware detection used `import torch`, which is not a dependency, so `device: auto` always fell back to CPU on GPU machines. Detection now uses CTranslate2's `get_cuda_device_count()`.

### Changed
- **User data location in installed builds** - Settings, the history database, logs, and saved recordings resolve to `%LOCALAPPDATA%\OpenWhisper` when running from the installer, since the install directory must be treated as read-only. Running from source is unchanged: paths stay relative to the working directory
- **`format_size_bytes` moved to `services/format_utils.py`** - It is generic display formatting, not Hugging Face logic, and its previous home forced unrelated modules to import `services.hf_access` just to render a size. Still re-exported from `services.hf_access` so existing imports keep working
- **Stylesheet asset paths are resolved absolutely** - Qt resolves relative `url()` references in a stylesheet against the process working directory, so the check-mark icon only loaded when the app was launched from the repository root. Paths are now made absolute at load time, and a missing stylesheet is logged instead of failing silently
- **"Transcription Engine" naming** - The main-window backend picker is now labeled "Transcription Engine" (was "Transcription Model"), reserving the word "model" for actual models (local Whisper checkpoints, cleanup chat models)
- **History Sidebar Redesign** - Single animation clock drives both the sidebar and window resize in lockstep (no more main-content wobble), fixed-width content is clipped instead of re-laid-out every frame, content populates before the first expand (no pop-in), section headers show counts, history cards show a model badge, and both sections share one scroll area
- Explicit overlay state routing via `OverlayState` enum and naming standardization
- Centralized module-level logging across services and UI
- Default hotkeys are numpad-aware on Windows/Linux (`kp *`, `kp -`)

### Removed
- **scipy dependency** - It was pulled in for a single `signal.resample` call that downsamples streaming preview chunks to 16 kHz, at a cost of ~110 MB installed. Replaced with an equivalent FFT resampler built on numpy (`services.streaming_transcriber.fft_resample`), verified to match `scipy.signal.resample` to float32 precision across up-, down-, and equal-length cases
- Experimental Meeting Mode and meeting insights (added and removed during this cycle; never in a tagged release)
- **Duplicate model controls in Settings** - "Default Model" (General tab) and the Whisper Model/Device/Compute combos (Advanced tab) duplicated the main window's engine dropdown and inline Engine Settings panel while writing the same settings keys; each choice now has a single home (engine dropdown; Engine Settings panel / Model Manager)
- Experimental live typing into the focused window (settings toggle and keystroke injection)

## [1.0.0] - 2026-01-10

### Added
- **Real-time Streaming Transcription** - Live text preview while recording with draggable overlay
- **Caret Paste Indicator** - Visual feedback showing where text will be pasted
- **Dynamic Streaming Settings** - Reconfigure streaming behavior without restart
- **Enhanced Crash Diagnostics** - Improved logging with Qt message handling for debugging
- **Window Geometry Persistence** - App remembers size and position between sessions
- **Audio Input Device Selection** - Choose your preferred microphone from settings

### Fixed
- Window vertical resizing not working properly
- Numpad hotkeys now correctly distinguished from regular number keys(Thanks meonester)
- Crashes on workstations without GPU or unsupported compute configurations
- Various stability improvements for CPU-only systems

### Changed
- Optimized CUDA/GPU detection and fallback behavior
- Improved model benchmark tooling
- Updated Python 3.12 recommendation for best compatibility
