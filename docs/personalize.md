# Personalize dictation

**Settings → Personalize** gathers everything that makes dictation sound and
spell like you: Dictionary, Snippets, Styles, Learned rules, Profiles, and
Commands. Basic → Dictation shows the same features in a Personalize group.

## Dictionary

Add names, product terms and jargon on **Settings → Personalize → Dictionary**.
Star the words that matter most; starred words go first wherever space is
limited.

- **Sounds like:** add how the speech engine tends to write a word ("cube
  control" for *kubectl*). Those spellings are replaced in every transcript,
  even with AI cleanup off.
- **Speech models** such as Local Whisper, Gemini Transcribe 1, Gemini 4,
  OpenAI speech models, Astra and remote Whisper use your words as
  recognition hints. Parakeet, Moonshine and Parakeet MLX fix them after
  recognition instead. The page says which applies to your engine.
- **AI cleanup** always receives the list and spells those words your way.
- **Learning:** with **Read text near the cursor** on (see Styles), correcting
  the same dictated word twice in the app you dictated into adds it as a
  **Learned** word with a **New** badge. Keep it or undo it on the page.
  Changing a word back after AI cleanup changed it counts the first time: the
  word is added with a **Kept as said** badge, and AI cleanup is told never to
  replace or respell it.
- Learned rules that only fix a spelling can be moved here in one click.

## Snippets

Say a trigger phrase to insert saved text, optionally filling in variables locally.

1. Open **Settings → Personalize → Snippets** and click **New snippet**.
2. Enter the trigger (for example *my calendar link*) and the text to insert.
3. Optionally turn on **Keep formatting** to write light Markdown (bold,
   italic, links, lists). Apps that accept rich text get the formatting; the
   rest get readable plain text.

Say the trigger on its own and the snippet replaces the whole dictation, with
AI cleanup skipped. Say it inside a sentence and the snippet is protected
during cleanup and inserted afterwards. Triggers ignore capitals and
punctuation. Snippets apply to live dictation only.

### Insert a variable

Choose **Insert variable** above the editor to add a field at the cursor.
For example, make a snippet triggered by *daily log* with the text
`## {{date}} — {{weekday}}`. When you dictate it, the fields use your
computer's local date and time.

| Field | Inserted value |
| --- | --- |
| `{{date}}`, `{{tomorrow}}` | Today or tomorrow in YYYY-MM-DD format |
| `{{time}}`, `{{datetime}}` | 24-hour HH:MM, optionally preceded by the date |
| `{{weekday}}` | Local day name |
| `{{app_name}}` | App or recognized site in focus at recording start, with app awareness on |
| `{{snippet:my email}}` | Plain text from the saved *my email* snippet. Pick a snippet without variables under **Saved snippet**. |
| `{{clipboard}}` | Up to 10,000 characters of plain text with **Allow clipboard text in this snippet** on |

Clipboard expansion only runs for your own dictation, including manual profile
dictation. Actions, program-started recordings and walkthroughs cannot use it.
Unavailable values, oversized clipboard contents and unknown fields leave the
token in place. Values are inserted after AI cleanup, so the snippet content
stays out of the cleanup prompt. The finished text can be saved in History,
synced, backed up or read by enabled tools and filters.

## Styles and app awareness

OpenWhisper notices which app you're dictating into, and in a browser sites
such as Gmail, Slack or Notion, using the operating system's own window
information. That stays on this computer.

On **Settings → Personalize → Styles** (the *Apps & styles* page):

- **Match tone to each app** gives Email, Work messages, Personal messages and
  Other their own tone: Formal, Casual or Very casual. Formal is the standard
  cleanup voice. Use **Choose apps for each style** to move an app or site
  to another group. Styles need AI cleanup to be on; existing setups start as Formal
  everywhere.
- Terminals never get line breaks, and code editors keep identifiers exactly
  as written, whatever the tone.
- **Read text near the cursor** (Windows, off by default) lets cleanup
  continue your sentence with the right spacing and capitals and spell names
  the way they already appear nearby. That text goes only to your AI cleanup
  provider with the dictation and is never saved. Password fields, terminals,
  OpenWhisper's own windows and apps on **Never read from** are never read.

## Recording overlay controls

Click the red square to stop and transcribe, or **×** to discard the
dictation. You can still cancel during transcription and AI cleanup.
When live words appear, **Copy preview** copies them while you keep
speaking. After dictation, **Copy final text** is available for three seconds.

Stop and Copy preview appear where clicking the overlay keeps your
destination app focused. Elsewhere, use your recording shortcut to stop.

![Recording, live preview, transcription, final copy and walkthrough controls](screenshots/overlay-controls.png)

## Paste into the original window

On Windows, **Paste into original window** under **Settings → App → General →
Output** sends a dictation to the window you were in when you started
recording. It needs **Paste into the active window** and is off by default.

The overlay shows that window's title in its top-left corner. When the text is
ready, OpenWhisper brings the window to the front, restoring it if minimised,
checks that it has the focus and pastes. The window stays in front afterwards.

**Keep the intended tab, document and text field selected.** OpenWhisper
remembers the window. A different field or tab in that window can receive
the paste. In a browser, a missing or changed title stops the paste, even
when only the unread count changed. Tabs with identical titles can still
look the same. The title stays in memory.

If the window closes, stops responding, is blocked by a dialog, runs with
higher privileges or cannot take focus, OpenWhisper skips the paste. The
text goes to History and, with **Copy to the clipboard** on, to the clipboard.
If the clipboard changes while preparing to paste, the newer copy wins.
Turning off this option during transcription or losing the saved preferences
also stops delivery. You can copy the transcript from History.

The desktop and taskbar have no paste target. Starting from OpenWhisper
only allows direct insertion in a still-focused Scratchpad. Command Mode,
transforms, actions and dictations started by another program are unaffected.

## Cleanup levels

**Settings → AI cleanup → Cleanup level** chooses how much cleanup changes:

| Level | What it does |
| --- | --- |
| Light | Punctuation, capitals, filler words and obvious recognition errors. |
| Medium | Light, plus spoken corrections ("at 2, actually 3" → "at 3"), spoken lists, and paragraphs. |
| High | Medium, plus removing false starts and tightening the wording. |

The AI cleanup switch remains the on/off control. A saved custom prompt shows
as **Custom** and replaces the level's instructions.

## Command Mode and transforms

Command Mode rewrites selected text from a spoken instruction.

1. Set a shortcut on **Settings → Personalize → Commands** (or Settings →
   Hotkeys). Command Mode follows your record mode: hold to speak in
   push-and-hold, press to start and again to stop in toggle.
2. Select text in any app, use the shortcut, and say what to change ("make
   this more concise", "translate to Spanish").
3. The rewrite replaces the selection.

With nothing selected, say what to write and it's typed at the cursor (turn
this off on the Commands page). Command Mode uses your AI cleanup model even
when cleanup is off. It never sends a copy shortcut to a terminal, never reads
apps on **Never read from** or password fields, and pastes only when it can
confirm the app hasn't changed; otherwise the result is copied for you to
paste. Rewritten text is saved in History with the original.

**Transforms** are saved rewrites (Polish, Make concise, Fix grammar, Prompt
engineer, or your own) with optional shortcuts that rewrite the selected text
in any app. The Scratchpad can apply them too.

## Languages

Pick **Languages I dictate in** on **Settings → Voice model**. With two or
more, switch between them from the chip on the dictation overlay, the tray's
**Language** menu, a shortcut, or the Omarchy bar. A switch applies to the
dictation in progress and never reloads the engine.

## Scratchpad and Stats

- **Scratchpad** (View menu, tray, an optional shortcut, or the Omarchy bar)
  is a floating notepad. Dictation goes straight into it while it's focused;
  notes save automatically and are included in backups.
- **Stats** (View → Stats or the tray) shows the words you dictated over the
  last 7 days, 30 days or all time, with time saved, speaking pace and your
  day streak. Below that, **Across OpenWhisper** has a row for each other
  feature you have used: meetings, audio files, walkthroughs, actions,
  commands, snippets and dictionary corrections, each with a small trend.
  Click a row to open that feature's past items or its Settings page.
  The rest shows when you dictate by weekday and hour, your top apps, and how
  your words split by kind of app, AI cleanup level and language. Only words
  you dictate count toward the streak and the milestone. Stats stay on this
  computer and survive Clear history and deleting a meeting; **Reset stats**
  starts every count over. Snippet, dictionary, action-name and screenshot
  counts start with the version that added them; meetings, files and
  walkthroughs already saved are counted the first time Stats opens.
