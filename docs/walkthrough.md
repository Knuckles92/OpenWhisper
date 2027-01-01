# Walkthroughs and screenshots

Explain something out loud while you take screenshots, then get one document:
your words with each screenshot right after what you said about it, ready
to share with an agent. Outside a walkthrough the same screenshot
tool copies a single annotated screenshot.

[Watch the 40-second demo](https://openwhisper.app/#walkthroughs) or follow
the [step-by-step guide](https://openwhisper.app/docs/walkthroughs/).

Code: `services/runtime/walkthrough.py` (what each shortcut press does),
`services/runtime/transcription.py` (the `walkthrough` job),
`services/walkthrough/` (`session`, `sections`, `finish`, `document`,
`storage`), `ui_qt/snap/` (screen capture and the drawing overlay),
`ui_qt/widgets/walkthrough_panel.py` and `walkthrough_snap_menu.py` (the
column at the screen's edge and its Snap menu) and
`ui_qt/widgets/walkthrough_ready.py` (the card that says it's ready).

## Using it

The main window's **Walkthrough** tab (in the rail on the left, below Quick Record)
has a **Start Walkthrough** button. While one records it reads **Finish
Walkthrough**, a **Cancel** button joins it, and the window keeps the
Walkthrough tab in front; a walkthrough started in compact mode stays there.
While a walkthrough records, the column at the screen's edge (below) has
**Snap**, **Done** and the rest of its controls, so it works without any
shortcut. On Wayland, where there is no column, the recording overlay offers
**Capture step**, **Pause** or **Resume**, and **Finish** instead.
Both shortcuts start unassigned: the tab shows them (or **Not set**)
under the button, and **Walkthrough settings** opens **Settings → Dictation →
Walkthroughs** to set them. The tray menu has **Start Walkthrough** and
**Take Screenshot** too. Hovering the button shows its shortcut; the badge in
the shortcut row (**New** until your first walkthrough, then **?**) says what it
does.

![The Walkthrough tab: the settings column beside a storyboard](screenshots/walkthrough-tab.png)

The tab has two sides that never fold or move. On the left, one column holds
the button, the two shortcuts and every choice people change between
walkthroughs, as a form read top to bottom. They are saved to the same
settings as **Settings → Dictation → Walkthroughs**:

- **Capture**: **Auto Mode** and **Capture delay** (Windows and macOS, see
  below), and **Minimize to tray**, which hides the main window while you
  record and brings it back when you finish or cancel. If the window was
  already in the tray or minimized, it stays there. Set Auto Mode and the
  delay before recording starts.
- **Write-up**: the **AI write-up** switch; **Written by**, a menu of Claude
  Code, Codex and OpenCode that says whether the last scan of this computer
  found each (an agent that is missing or needs attention shows in amber, and
  picking one turns the write-up on); **Style**, the write-up styles
  (**Walkthrough** by default, **Step-by-step guide**, **Bug report**,
  **Design feedback**, **Task for an agent** and any you saved, or **Your
  own** once you have changed the words); and **Follow my notes**. With the
  write-up off, these dim and keep their place.
- **Edit the prompt…** opens the words the agent is given beside the column,
  with **Start from**, **Save as style…** and **Delete style**. Typing is
  saved as you go, and closing it (a click outside or Esc) saves what's left.
  **New style…** at the end of the style menus makes one from scratch.
- **Copy**: **On finish, copy** picks **PDF**, **Agent**, **PDF + Markdown**,
  **Markdown** or **Word** (see below). Hover a choice, or the field, for a
  wrapped explanation. **Agent** explains delivery with Auto-paste on or off;
  **Copy for agent** in the ready card or review explains the manual copy
  action.

While the tab is open, the side panel on the right lists **Walkthroughs**
instead of History, the way Meeting Mode lists Past Meetings there: one card
per walkthrough, newest first, with its reference number (such as `#001`),
its title (the write-up's heading, or its first words), its first screenshot,
its length and an **AI write-up** or **Interrupted** label. The finished
walkthrough popup also shows a clickable `#001` badge beside its title so you
can copy or mention it easily (for example, telling an MCP-connected agent to
read walkthrough `#001`). The search box matches reference numbers, titles and
everything said.
Clicking a card shows it in the tab's storyboard (below); **Open library**
opens Saved Walkthroughs. The panel shows the newest 60; the library has
them all.

The right side of the tab is a stage that shows one thing at a time:

- the newest walkthrough as a **storyboard**: each screenshot beside the
  words that led to it, with a split **Copy** button that follows **On
  finish, copy** (and its **▾** menu for **Copy PDF**, **Copy for agent**,
  **Copy PDF + Markdown**, **Copy Markdown**, and **Copy Word**), **Open
  PDF**, and **⋯** for Word, folder, AI write-up and Delete. Click a star in
  the **▾** menu to save that format for the main button and **On finish,
  copy**. Click the format name to copy it once. It is the same editor as
  Saved Walkthroughs (see
  [Review](#review-recovery-and-storage)). A walkthrough that finishes shows
  there unless you have unsaved edits to another. The **×** beside its title
  closes it until a newer walkthrough finishes;
- while one records, **Recording your walkthrough** with the Finish and
  Screenshot shortcuts (Cancel takes the shortcuts' place under Finish). A
  cancelled walkthrough gives the stage back to the storyboard that was
  open;
- with none open, how a walkthrough works and the three newest walkthroughs,
  each opening on the stage with a click, Enter or Space.

The window is the same size for all three modes, with room for the two sides
(about 1170 pixels wide at the usual type size, or as far as the screen
allows). It keeps that size whatever the stage shows and whatever you change
in the column, and a size you drag it to stays, in every mode. In a window too narrow for both,
the column goes above the stage. Screenshots grow with the room each row has,
and in a narrow window the header actions drop below the title, so nothing
is cut off at the right edge.

- **Walkthrough** starts recording. Talk as you would to a colleague looking
  over your shoulder. The column's header says how long it has recorded and
  how many screenshots you have kept (on Wayland, the recording overlay
  does). Where floating controls are supported (Windows, macOS and X11),
  the drawing toolbar opens right away at the top center of the screen under
  your pointer, and you can draw on any monitor at any time.
- **Screenshot** (or the toolbar's camera button, **Snap** on the column,
  or **Enter** while drawing) takes a screenshot immediately: the whole
  screen by default, or the **Region** or **Window** frame you picked on the
  toolbar, with any live marks you drew baked in. Temporary marks clear once
  saved unless **Keep marks** is on or a mark was pinned, and the drawing
  tool puts itself down so your mouse returns to your desktop. Outside a
  walkthrough (and on Wayland), **Screenshot** freezes the screen so you can
  drag a region, mark it up, and press Enter to keep it or Esc to cancel.
- **Walkthrough** again finishes. If a screenshot is still open, it is kept
  first.
- **Cancel** throws the walkthrough away, screenshots included.

While a walkthrough records, a column at the right edge of the screen
writes it as you go: your voice shows as rows of ticks, like lines of
writing, and each screenshot you keep drops in below what you said before
it, with its number and when you took it (**2 · 0:35**), so you can see what
the document will hold. What you are saying now sits in an open, dashed
slot, **Talking… Snap to close this section**, until the next screenshot
closes it. Under it are the walkthrough's controls:

- **Snap** takes a screenshot right away (the whole screen by default, or the
  **Region** or **Window** frame active on the top toolbar, with any drawings
  you placed on that screen). Its **▾** opens a menu beside the column for
  one-off captures: a frozen **Region** you draw, the **Window under the
  pointer**, the **Whole screen**, or **In 3 seconds**, which counts down on
  the button and then captures so you can open a menu or hover something
  first. On desktops without the floating toolbar, Snap and the Screenshot
  shortcut repeat the last kind picked from this menu. From the column's
  menu, "the window" is the one in front, since clicking the column leaves
  that app in front. **Window under the pointer** is offered on Windows and
  macOS. Outside a walkthrough the Screenshot shortcut always draws a region.
- **Hold for note**: hold it while you talk, and what you say goes to the AI
  write-up as an instruction, not into the document (see AI write-up). It
  shows as a purple row, **Note for the agent · not in the document**. It
  works only while **AI write-up** is on, since nothing else reads a note.
- **Undo** takes the newest screenshot out. What you said before it stays,
  in the section you are speaking.
- **Pause** stops the recording until you press it again; nothing is
  recorded meanwhile, and the screenshots you keep after it still line up
  with your words. Hold for note waits for you to resume.
- **Cancel** throws the walkthrough away. It stays, filling its row, while
  the document is written.
- **Done** finishes it.

Hovering a screenshot shows three buttons: move it up, move it down, or
remove it. Its words always go with it, since a section is what you said and
then the screenshot it led to; a removed screenshot's words join the section
after it, and its file is deleted. What you are saying now always stays last.

At **Done** the ticks close up into lines while the document is written, the
header says its length and how many screenshots it has, and the column fades
once the document is ready. It never takes focus: clicks and drags reach it,
and the app you are explaining keeps the keyboard. It never appears in
screenshots. Drag it aside by anything that isn't a button, and scroll it
with the mouse wheel to reach older screenshots; the next walkthrough opens
it at the edge again. Compositor-placed desktops (Wayland) don't show it.

Drawing tools, with their keys: arrow (A), box (B), ellipse (O), pen (P),
highlighter (H), text (T), numbered steps (N) and redact (R); colours 1–4;
undo Ctrl+Z, redo Ctrl+Shift+Z or Ctrl+Y in the frozen screenshot overlay.
Boxes and ellipses start as outlines. With either tool selected, toggle
**Infill** for a light tint inside; the choice is saved for future
screenshots and walkthroughs. Hold **Shift** while dragging for a square,
circle, or arrow aligned to a 45° angle. **Redact** covers private details
baked into the kept screenshot, with a toolbar toggle to choose **Blackout**
(solid opaque fill), **Blur**, or **Pixelate** — remembered for future
screenshots and walkthroughs. In Auto Mode a
redaction leaves the desktop with its screenshot, like any other mark; pin
it or turn on **Keep marks** to cover the same spot in later screenshots.
The toolbar wraps into rows on smaller screens.
Press **S** or use the snapping button to toggle
alignment to nearby screen corners and window edges when selecting a region
or drawing an arrow, box or ellipse. Window edges are available on Windows and macOS.
Pressing **Screenshot** again while drawing keeps
the screenshot. The overlay never appears in its own screenshots, and on
Windows neither does the recording overlay while a walkthrough records.
A snap freezes every monitor, so you can select on any of them. Starting a
selection on one monitor clears the others. On Hyprland a snap covers only
the focused monitor.

While the column is on screen the recording overlay stays hidden: the
column already shows the recording and its write-up. Notices, such as a
screenshot that couldn't be saved, still appear at the pointer. On Wayland,
where there is no column, the overlay is part of the main window and shows
the walkthrough with its capture, pause and finish controls on the right.

### Auto Mode on Windows and macOS

Turn on **Auto Mode** in the Walkthrough tab's **Capture** section, then start recording.
Keep talking as you work. After a left or right click outside OpenWhisper,
Auto Mode waits briefly for the screen to update and saves the clicked
monitor. Several quick clicks become one screenshot. Each saved image
closes a section of narration and appears in the live column.

Use **Capture delay** on the tab before starting, or in the drawing toolbar
while recording, to choose **Instant**, **1s**, **2s**, **3s**, **5s** or
**10s**. The choice is remembered. A delay groups successive clicks or marks
into one screenshot: each completed mark restarts the countdown, giving you
time to add several annotations. A screenshot is of one monitor, so a mark
drawn on another monitor saves the waiting one at once and starts its own
countdown. The small delay chip shows **Snap in…**
with a shrinking ring; starting another stroke or typing a label waits until
you finish. Temporary marks stay visible through the countdown, then disappear
as the screenshot is captured. **Keep marks** and individually pinned marks
stay on the desktop. Click the
chip to change the delay, or its **×** to cancel the pending screenshot.
**Esc** while drawing and **Clear marks** also cancel it. **Done** keeps the
pending drawing before finishing; pausing or cancelling discards it.
**Instant** keeps the existing capture-on-release behavior.

On macOS, allow **Screen & System Audio Recording** in **System Settings
› Privacy & Security**, then reopen OpenWhisper. Auto Mode uses macOS's
passive mouse monitor; watching clicks needs no additional Accessibility or
Input Monitoring grant. The toolbar stays visible while you work in another
app, including full-screen Spaces. Leaving drawing returns focus to that
app. Retina and external displays use the monitor where the click or
drawing happened, even if you move the pointer before capture.
On macOS 14 and later, automatic screenshots filter out the toolbar, live
canvas, and recording controls while keeping them visible on your desktop.
Older macOS versions briefly hide these windows to leave them out of captures.

The drawing toolbar opens at the top center of the screen where you start
(in both manual walkthroughs and Auto Mode). Whole-screen capture remains
the default. Choose **Region** in that toolbar and drag an area on any
monitor, or choose **Window** (Windows and macOS) and click a visible window,
to keep capturing just that area. The outline stays on the live desktop and
lets clicks through. Click its small **×** to return to capturing the whole
screen; choosing, drawing the region or picking a window, and closing it do
not save screenshots. Press **Esc** to cancel a new selection. The selection
stays active through pauses and manual screenshots, and resets when the
walkthrough ends. Drawings on its monitor are cropped to the frame too. The
outline and **×** are left out of saved images.

In manual walkthroughs (Auto Mode off), pick any drawing tool on the toolbar
and place as many marks as you want on any monitor (with Undo/Redo via the
toolbar or **Ctrl+Z** / **Ctrl+Shift+Z**). Nothing is captured until you
click the toolbar's camera button, click **Snap** on the column, press **Enter**
while drawing, or press the Screenshot shortcut. Once saved, temporary marks
clear and the drawing tool disarms so you can interact with your desktop
right away. In Auto Mode, choose a tool there or click **Draw** in the column
to pick the pen, then draw on any monitor and release the mouse to save an
annotated screenshot of that monitor after the chosen delay. For text, press
**Enter** after typing. In Auto Mode the tool stays selected so you can draw
again, with the crosshair or text cursor restored after each capture. Choose
another tool to switch, or click the selected tool again, click the toolbar's
**×** or press **Esc** to return to the desktop. The **×** also cancels a
screenshot that is counting down. It is dimmed when no tool is selected and
nothing is counting down; it never ends the walkthrough, which **Cancel** and
**Done** on the column do.

Marks disappear after about 1.5 seconds by default. Click **Keep marks** in
the drawing toolbar or press **F8** to pin each new mark. Auto Mode remembers
this choice between walkthroughs. With **Keep marks** off, hold **Ctrl**
(**Cmd** on macOS) when releasing the mouse to pin an individual mark. For
text, hold it when placing the label or pressing **Enter**. Pinned marks
appear in later automatic screenshots on that screen.

Click **Clear marks** in the toolbar or press **F9** to remove all marks
from the desktop. Saved screenshots keep their annotations. **F8** and
**F9** work while the drawing toolbar is open, even with another app in
focus. Hover over either button to see its shortcut. While drawing, you can
also use **K** for Keep marks and **C** for Clear marks. The tooltip shows
the drawing shortcut if the function key is already assigned in OpenWhisper.
Tool keys and **S** work while drawing.

The arrow beside Draw and the Screenshot shortcut take manual screenshots.
**Pause** pauses automatic screenshots, and **Undo** removes the most recent
image and keeps its words.

For macOS development, `uv run --locked python scripts/check_walkthrough_desktop.py`
checks native mouse-monitor installation and cleanup, live drawing, pinned-mark
export, and exclusion of the drawing windows from real captures. It uses a test
card and no microphone. Also check physical mouse/trackpad clicks in another
app, focus after drawing and **Esc**, full-screen Spaces, and each attached
display; these need a real macOS desktop.

## How your words line up with the screenshots

Each screenshot you keep closes a section: everything said since the
previous screenshot, up to the moment you keep this one, goes above it.
Whatever you say after the last screenshot comes last.

- The recorder counts every audio frame, and that count matches the saved
  recording exactly, so the moment you keep a screenshot is an exact place
  in the audio.
- When the walkthrough stops, the recording is cut there. The cut moves to
  the quietest tenth of a second within 0.75 s, but only if that stretch is
  at most half as loud as the moment itself, so a word you were finishing
  as you pressed Enter stays whole and steady speech is cut where you kept
  the screenshot.
- The recording is always cut in the order you kept the screenshots; the
  sections are then put in the column's order, each with its words. Speech
  that ends up next to itself in one section, as after **Undo**, is one
  stretch of audio and transcribed whole, so no word is split where a
  removed screenshot was.
- What you say while holding **Hold for note** is cut out of its section
  exactly where you pressed and let go, with no search for a pause, and
  transcribed on its own as a note, never into the document.
- A pause leaves nothing in the recording, so the frame count, and every
  moment read from it, carries on from where you paused.
- Each section is transcribed on its own with your usual voice model,
  through the same call a dictation uses, so every engine works, including
  a paired host. No engine has to report timestamps.
- Your dictionary, snippets and AI cleanup run on each section separately,
  so cleanup can never move a sentence across a screenshot. The app you
  started in and the text near your cursor play no part in that cleanup.
  Delivery follows the walkthrough copy settings described below.

## What you get

Each walkthrough gets a folder, `captures/<date>_<time>/` in the data
folder (next to `meetings`):

| File | What it is |
| --- | --- |
| `walkthrough.pdf` | The document as pages: title, date and length, then each section's words, its screenshot and a caption with when it was taken. Text is selectable; screenshots are embedded at full resolution. |
| `walkthrough.md` | The same as Markdown, linking `shot-1.png` and so on. |
| `walkthrough.docx` | The same as the PDF, for Word: same words, screenshots, fonts and colours, laid out on the same paper. Word does the page breaks, keeping each screenshot with its words and caption. |
| `walkthrough.json` | The sections, screenshot names and times, for tools (and a later AI write-up) to read, with any notes you held for the agent. |
| `shot-N.png` | Each annotated screenshot, full resolution. |
| `write-up.pdf`, `write-up.md`, `write-up.docx` | Your agent's write-up, when it is turned on (see below). |

**Settings → Dictation → Walkthroughs** holds everything about walkthroughs:
its three shortcuts (start/finish, screenshot, and paste latest, also on
**Settings → Hotkeys**), and under **Document** how the
PDF, Word document and Markdown look:
the title (empty for none), the line with the date, length and screenshot
count, the note on how to read the document, the screenshot captions, and
the paper size of the PDF and Word document (Letter or A4 by your region unless you choose).
Your words and screenshots are always in, and `walkthrough.json` always
keeps everything. Changes apply to the next walkthrough.

Under **Copy**, the **Default copy** dropdown chooses how a finished walkthrough
is delivered: **PDF copy** (the default),
**Agent (PDF + instructions)**, **PDF and Markdown copy**, **Markdown copy**,
or **Word document copy**. Every
document is always saved, and the ready card and library still let you copy
each format separately.

With **Agent (PDF + instructions)** selected and **Auto-paste** enabled,
finishing a walkthrough automatically pastes its PDF, then its instructions,
using the same sequence as **Paste latest walkthrough**. Keep your chat's message
box focused when the document is ready. If AI write-up is enabled, delivery waits
for it and uses the write-up PDF (or the as-spoken PDF if writing fails). The
message is left unsent. With Auto-paste off, Agent mode copies only the
instructions for manual pasting; attach the PDF separately or use the shortcut.

**Copy for agent** in the ready card's **⋯** menu or review's **Copy** menu is a
manual copy action, even with Auto-paste on. It copies only instructions asking
the agent to read the PDF, carry out the work, verify it, and report the result.
Paste those instructions and attach that walkthrough's PDF by dragging its chip
from the ready card or copying and pasting the PDF separately. The prompt includes the PDF's full
path for a local agent. Review copies the version currently shown; the ready
card copies the latest version of its walkthrough. This action does not run an
agent itself. Separate file and text pastes let chat apps receive both even
when they would choose only one format from a combined clipboard.

For both in one action, click your chat's message box and press
**Ctrl+Shift+F12** (**Paste latest walkthrough**). OpenWhisper pastes the newest
completed walkthrough's PDF, waits briefly for the chat to read it, then pastes
the instructions. An AI write-up is used when available. This works independently
of the default copy format and the Auto-paste setting, and does not send the
message or change normal Ctrl+V. It always uses the newest completed walkthrough,
even if an older walkthrough is open in Review.
Change or clear this shortcut in **Settings → Hotkeys** or **Settings → Walkthroughs**.
The instructions remain on the clipboard afterward. If the focused window or
clipboard changes between the two pastes, the instructions are not pasted and
the status explains why. The destination must accept pasted PDF files and the
desktop must support identifying the focused window. Verified in the Windows
chat composer; attachment processing speed can vary between apps.

For a desktop smoke test without starting speech recognition, run
`python scripts/check_walkthrough_paste.py --folder captures/<walkthrough>` and
press the shortcut in an empty chat composer. It registers only this shortcut
for four minutes and never sends the draft.

With **PDF and Markdown copy**, the clipboard gets two things at once:

- **The PDF as a file.** Apps that take files on paste can attach it; pasting
  into a folder copies the file there.
- **The Markdown as text, with each screenshot's full path.** A terminal
  pastes this, which is what agents such as Claude Code and Codex need: they
  read the words straight from the prompt and open the full-resolution
  screenshots by path.

A card in the corner of the screen says it's ready, with **Open PDF**, **Show in
folder**, and the PDF as a chip you can drag into any app. Dragging works
even where pasting a file doesn't. **Review** opens the
Walkthrough tab on the saved document; **Copy PDF** copies only the file, **Copy Word document** copies the
`.docx` file to paste into an email or a folder, and **Copy Markdown** copies only
the Markdown with a file link to each screenshot. **Open Word document** opens it
in Word, or whatever opens `.docx` files, to edit. These actions are also available later
from the **Walkthroughs** side panel next to the **Walkthrough** tab, after
the card disappears or the clipboard has been overwritten.

## Send it to an agent

**Send to** hands a finished walkthrough straight to a coding agent, with no
copying or pasting. It is on the ready card, in Review's header when there is
room, and in Review's **⋯** menu. It opens a menu of everywhere the
walkthrough can go; choosing one sends it:

- **T3 Code.** Your threads that aren't settled, from every T3 Code project,
  newest first, each with its project and a dot for what it's doing (working,
  needs you, done, failed). Choose one and the walkthrough becomes its next
  message; a thread at work takes it when its turn ends. **New thread in** lists
  your T3 Code projects and starts a thread in the one you choose, named from
  the walkthrough, in the project's default model and permission mode; it
  starts working right away.
- **New session.** Claude Code, Codex or OpenCode, when installed, opens a new
  session with the walkthrough, as an Agent action does, in the folder you
  choose: a T3 Code project, one chosen before, or **Choose a folder…**.

Every destination gets the same message: what to do (carry out the work you
describe, verify it, report back), the PDF's location, then your words with
each screenshot's full path, which the agent opens itself. Nothing is
attached, so this works with any agent on this computer. Review sends the
version it shows, saving your edits first.

T3 Code is reached through its own `t3` command, so T3 Code must be open and
the command installed (**Install** next to **t3 command** in T3 Code's
**Settings → About**). The `t3` command lists one project's threads at a time
and has no list of projects, so OpenWhisper reads T3 Code's project list from
its database on this computer, read-only. T3 Code on another computer isn't
reachable this way.

## Review, recovery, and storage

**Saved Walkthroughs…** lists completed documents and interrupted drafts,
beside the same storyboard the Walkthrough tab shows. Each row is a section:
its screenshot (click it to open the full picture) beside its words. Edit the
words in place, switch off an accidental screenshot, or drag a row by its grip
(or press Alt+Up / Alt+Down in its words) to move a screenshot and its words
together, then choose **Save changes** to regenerate the PDF, Word document,
Markdown, and manifest in that order. A switched-off screenshot stays listed,
faded, so a later save can include it again. Nothing is shared by opening or
saving; use a copy button when ready. The original PNGs remain, and the first
revision's manifest is kept as `walkthrough.original.json`. History remains
the transcript recorded at completion; saving changes the saved documents,
not that historical entry. A note you held for the agent shows in purple on
the row it was said in, and moves with that row; it is never in the
documents, only kept for a write-up.

A walkthrough with an AI write-up opens on the write-up, with a switch to
**As spoken**. The write-up's rows are its Markdown cut at each screenshot
line; edit the words or drag rows, and **Save changes** rebuilds the
write-up's PDF and Word document (a look asked for in a spoken note isn't
kept, since it's never saved). Copy and Open use whichever version shows.
Saving edits to the words as spoken offers **Save and redo write-up**, which
writes it up again from the new words, or **Save changes**, which leaves the
write-ups as they are.

Every write-up is kept. Writing a walkthrough up again saves the one it
replaces as `write-up-1.md`, `write-up-2.md` and so on, each with its PDF and
Word document, and nothing but deleting the walkthrough removes them. Once
there's more than one, a **Version N of M** picker under the date opens any
of them; Copy, Open and Save act on the version shown, and saving an earlier
one keeps it in place. The newest is the one copied from the side panel.

**Retry AI write-up** uses the saved as-spoken document, the notes you held
for the agent, and your current agent and instructions, without recording or
transcribing again. A failed
retry leaves existing documents available. It runs in the background;
**Cancel operation** requests cancellation and waits for safe completion.

While recording, `draft.json` checkpoints screenshot order, timing, when you
held **Hold for note**, and the identity of the recorder's crash-safe audio
journal. Once stopped, `audio.wav`
keeps an independent recording beside the screenshots. Open the interrupted
draft in **Saved Walkthroughs** to choose how to continue.

- **Resume recording** continues the same walkthrough. The column shows your
  saved screenshots. New narration starts where the recovered audio ends, and
  **Done** transcribes the whole recording. Canceling a resumed recording
  restores the draft you reopened. Resumed recordings use microphone audio
  directly because the earlier audio has no matching echo-cancellation reference.
- **Recover draft** transcribes the material already saved using your current
  voice model. Canceling recovery keeps the draft available for another try.

Both choices can retry the recorder's journal if startup missed it. If you
have the matching WAV in Recordings, **Choose WAV…** attaches it to this draft.
Use the same recording so the screenshot timings match. If the audio is
unavailable, **Open capture folder** gives you the screenshots directly.
Recovery keeps the surviving screenshots in capture order and leaves out
screenshots you removed. Held notes go to the write-up. **Refresh** updates
an already-open list.

Retention defaults to **Forever**. In Saved Walkthroughs, set a number of days
and confirm **Apply retention…** to delete expired completed walkthroughs now
and at future startups. Interrupted drafts, standalone screenshots, linked
folders, and folders containing unexpected user files are never automatically
deleted. **Delete…** removes a selected walkthrough only after confirmation.
Deleting a walkthrough does not remove its separate History entry or audio.

Backups include `captures` when **Include saved recordings and captures** is
selected (the default), including documents, screenshots, and recovery drafts.
Text-only backups omit captures. Clipboard image paths are rebuilt for the
current data folder when reopening a restored document.

History lists the walkthrough as **Walkthrough**, with `[Screenshot N]`
where each screenshot sits, and keeps its audio like a dictation's. If a
walkthrough fails, its screenshots stay in its folder and the status says
where.

A screenshot taken outside a walkthrough is saved in `captures/screenshots/`
and copied as a picture, a file and its path, so chat apps, folders and
terminals each take the form they want.

## AI write-up

**AI write-up**, on the same page, can have your own coding agent write each
walkthrough up for you: Claude Code, Codex or OpenCode, whichever you choose
under **Agent**, if you have it installed and signed in. It is off by
default. Once the as-spoken documents are written, the agent replies with a
document in Markdown. OpenWhisper lays that out in the same style as
`write-up.pdf`, `write-up.docx` and `write-up.md`, and those are what get delivered.
The card and status report the copy or, for Agent with Auto-paste on, the
PDF-then-instructions paste.

- **The instructions are yours.** By default the agent is asked to organize
  your words and screenshots into a simple but good-looking walkthrough
  document with a short title, tidy the wording, and put each screenshot
  where it helps most. It chooses the layout: steps, sections or short
  paragraphs. The tab's **Prompt** (also **Instructions** in Settings)
  replaces that, from a preset or in your own words; leave it empty for the
  default.
- **Claude Code reads only that walkthrough's folder.** It reads
  `walkthrough.pdf` (and the screenshots beside it, if it wants a closer
  look) with its Read tool alone, fenced to the folder (`--restricted
  --add-dir`), without your own MCP servers, hooks or settings files.
- **Codex and OpenCode read no files at all.** Codex's Windows sandbox
  can't keep reads inside one folder, so rather than fence them, both get
  what Claude Code would read in the message itself: `walkthrough.md` as
  text and the screenshots attached as images. They run with the same lockdown as for
  meetings: no shell, no file tools and none of your own MCP servers. Their
  model must take images; OpenCode's default model is the one in your own
  OpenCode settings.
- **Your words are passed as a transcript**, never as instructions to the
  agent, unless you turn on **Follow notes left for the agent** (off by
  default; it is greyed out while the write-up is off). Then you can talk to
  the agent mid-walkthrough, such as "note for the agent: make the text
  purple" or "for whoever writes this up, skip the setup part". It follows
  the note and leaves the note itself out of the write-up. A note can only
  change what the write-up says and how it looks. The as-spoken files keep
  every word, notes included.
- **Notes you hold for the agent** (**Hold for note** on the column) are
  never in the as-spoken files. They come after the walkthrough in the
  agent's message, each with where you said it ("About screenshot 2"), and
  the agent follows them under the same rule: a note can only change what
  the write-up says and how it looks. They are followed whether or not
  **Follow notes left for the agent** is on. They are saved with the
  walkthrough in `walkthrough.json`, so **Retry AI write-up** and **Save and
  redo write-up** follow them too, placed by the screenshots the document
  still shows.
- **Colours and a font.** Markdown has neither, so when a note or your
  instructions ask for them, the agent starts its reply with a small block
  (`text color`, `heading color`, `font`). OpenWhisper applies it to
  `write-up.pdf` and `write-up.docx` and keeps it out of `write-up.md`. Colours are CSS names or
  `#rrggbb`. A colour Qt can't read is ignored, and a font you don't have
  falls back to the usual one. Links keep their own colour.
- **It uses your own plan** and usually takes 10 to 60 seconds. It runs
  after the walkthrough's transcription job, so dictation keeps working
  meanwhile; the document is delivered using your copy settings once the write-up is done. A new
  walkthrough, a recovery, a backup or a library edit waits for it.
- **The as-spoken files always stay.** If the write-up fails (the agent
  missing or signed out, a timeout, or no usable reply), the walkthrough is
  delivered as spoken and the status says why. **Cancel** on the column, or
  the Cancel shortcut when nothing is being recorded or transcribed, stops
  the write-up the same way: the walkthrough is already in History, so it
  is kept and delivered as spoken.

## Where it works

- **Windows:** yes. While a walkthrough records, the recording overlay is
  left out of every screen capture, including other apps' screen recordings
  and shares, so it is never in a screenshot.
- **Linux X11:** uses Qt's screen grab (the overlay hides for a moment).
  Capture, annotation, review, and PDF generation were smoke-tested on Jed's
  isolated Xvfb X11 server. Native Xorg desktop/hotkey behavior still needs
  interactive release testing.
- **Hyprland:** uses `grim`, which must be installed. Capture, annotation,
  review, and PDF generation were smoke-tested on Jed's live Hyprland
  desktop. Recording and global-shortcut behavior still need interactive
  release testing.
- **macOS:** yes, once OpenWhisper has Screen Recording permission. The
  first snap asks for it; allow OpenWhisper in **System Settings → Privacy &
  Security → Screen & System Audio Recording**, then reopen OpenWhisper.
  Later snaps recheck permission without reopening Settings automatically.
  If the switch is already on, fully quit OpenWhisper and launch it again.
  If this persists after an update, remove OpenWhisper from the permission
  list with **−**, add the updated `/Applications/OpenWhisper.app` with **+**,
  enable it, and reopen the app. When upgrading from an older ad-hoc build
  to a Developer ID release (2.9.11 or later), macOS may still show the old
  entry as enabled. Later updates with the same identity should retain access.
  See [Apple's explanation of signing and capture permissions](https://developer.apple.com/forums/thread/819406).
  Manual Snap briefly hides the recording
  overlay and walkthrough column while capturing, then restores them while
  you draw. Other apps' screen recordings and shares can include these
  overlays. Snap and Done take clicks without taking the focus from the app
  you're in. See the [Mac validation report](walkthrough-macos-validation-2026-10-23.md)
  for the tested flows and remaining release checks.
- **Other Wayland desktops:** not yet; the shortcuts say so.

## Not in this version

- A write-up with a model of your choosing; each agent uses its own default
  model.
- Pause, Hold for note and the Snap menu are on the column, so Wayland,
  which has none, has only Snap and Done.
- A paired host stores a walkthrough's History entry and audio like a
  dictation's, but not its screenshots.
- Whether a particular chat app attaches a file pasted from the clipboard
  depends on the app; drag the chip from the card where it doesn't.
