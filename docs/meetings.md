# Meeting Mode

Meeting Mode records your microphone and system audio on Windows and macOS 13+ (Linux system audio is available as a [preview](linux-system-audio.md)).

## First-time setup and audio check

Before your first meeting, setup checks speech transcription and live speaker labels. Reopen these checks any time with **Meeting setup…**.

- **Local speech:** Checks model files and offers to download missing ones. Unless you save a meeting-specific model, compatible computers reuse your selected native Parakeet model.
- **Remote speech:** Contacts your paired host and checks that its active model supports meetings. If the host is unavailable, choose **Recheck speech and speakers** once it is ready (this keeps your audio check results).
- **Audio check:** Choose **Check audio** and say a few words. OpenWhisper then plays a short tone through your default speakers or headphones to test system audio, reports microphone and system audio results separately, and discards the test audio.
- **Warnings and fallbacks:** If you start with a warning, the start button describes the limitation. On macOS before 14.2, denied system-audio permission offers a microphone-only start. Linux preview hosts include the same setup.

## Running a meeting

Open **Meeting Mode** to start a call:

- **Meeting brief:** Add an optional brief to guide AI notes and the live copilot; you can edit it during the meeting.
- **In-app workspace:** Follow the live transcript, AI insights, and timestamped quick notes inside the app.
- **Browser dashboard and guest link:** Turn on **Web UI** on the Meeting Mode tab, or enable **Settings → Meeting Mode → Dashboard → Launch Web UI with meetings**.
- **Background finalization:** After transcription finishes, **Continue in the background** lets you start another meeting while reports complete.

## Screenshots during meetings

Capture and annotate visuals alongside your meeting timeline:

1. During a meeting, choose **Snap screenshot**, drag a region, and optionally mark it up.
2. Press **Enter** to keep it or **Esc** to cancel.
3. Choose **View** to open screenshots by recording time.

After the meeting, right-click a local recording in **Past Meetings**, choose **Read meeting…**, and open **Screenshots** to review, copy, or save an image.

Screenshots are saved as PNGs alongside the recording, including in recording backups and configured paired record storage. They stay out of the browser dashboard, guest links, AI notes, and transcript exports.

## Long-meeting check-ins

To get a periodic reminder during long meetings, choose an interval under **Settings → Meeting Mode → Call detection → Meeting check-in**.

- Off by default; works even when you start recording manually.
- Paused time does not count toward the interval.
- Choose **Keep recording** or close the reminder to be asked again after another interval.
- **End meeting** asks for confirmation. Ignoring the reminder leaves the recording running.

## Quick Record during meetings

You can dictate into another app without stopping a meeting. Use your usual recording shortcut or open **Quick Record**, wait for the recording overlay, dictate, and stop as usual.

- Quick Record takes only the meeting microphone; system audio continues recording normally.
- When both speech engines are local, dictation reuses the meeting's loaded model. The transcript appears after you stop, using your normal dictation history, cloud processing, and paste settings.
- Choose **Settings → Meeting Mode → Voice & speakers → Quick Record during meetings** (changes apply to the next dictation):
  - **Private (default):** Replaces your microphone with silence in the meeting recording, live preview, and transcript while you dictate.
  - **Shared:** Keeps your microphone in the meeting too. Canceling Quick Record leaves that meeting audio intact.
- **Mute yourself in the call app separately** if other participants should not hear you.

## Reviewing and editing past meetings

Find completed recordings in **Past Meetings**:

1. Select a saved meeting and choose **Edit meeting** to rename it, add personal notes, edit or remove notes and minutes, and label speakers.
2. In the **Transcript** tab, select one or more rows and choose **Assign speaker** to fix attribution.
3. Select **Save changes** to apply all edits together.

## AI insights, review, and Fast judgments

- **AI setup:** See [AI and meeting setup](meeting-intelligence.md) for engines (Pi, Claude Code, Codex, OpenCode, external MCP) and endpoints.
- **Insight review:** Optional [insight review](meeting-insight-review.md) helps clarify uncertain decisions and commitments.
- **Fast judgments:** [Fast judgments](typesafe-fast-judgments.md) add citation checks, meaning-based history search, and live meeting cues. Enable them under **Meeting Mode → Fast judgments** using a TypeSafe key, your existing OpenRouter key, an OpenAI key (OpenAI Decisions), or your own text model. With a local text model they send nothing, and live cues and history search work even with AI insights off.
- **Reliability:** See [Recording and transcription reliability](reliability.md) for queue handling and interrupted-meeting recovery.
