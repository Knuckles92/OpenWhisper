# Cleanup profiles

Profiles turn dictated speech into a reusable output format. **Support ticket**
and **Email** are included as editable starters.

Select **Plain dictation** for a transcript without AI cleanup. To fix
punctuation and remove filler words, select **Standard cleanup**. It uses the
level, prompt and learned rules in **Settings → AI cleanup**, so it has no editor
of its own and can't be deleted. Click **Start Recording** to begin.

1. On **Quick Record**, click **+ New profile**. To change a profile you
   have, right-click its tile and choose **Edit this profile…**, or click **Edit
   profiles** to see them all in **Settings → Profiles**.
2. Give it a name, then say what should come back: the structure, headings, tone
   and details you want. You can also start from an idea, such as **Chat message**
   or **Meeting notes**, and change it.
3. Its colour and icon are chosen for you. Click a colour, or click the icon to
   pick another. Quick Record uses them too.
4. Under **Try it**, change the sample words if you like and click **Try it** to
   see what the profile makes of them. It uses the instructions as typed, saved or
   not, and sends the words to your AI cleanup provider. Nothing is pasted or
   added to History.
5. Optionally set a recording shortcut. Click the shortcut field, press the keys,
   then release them. Escape cancels; **Clear** removes the shortcut. A shortcut
   already used by another profile or a standard action can't be saved. Turn off
   **Also follow my learned rules** to leave those out.
6. Click **Save**. Select the profile on Quick Record, then click **Start Recording**.
   You can also press its dedicated shortcut from another app. Press the shortcut
   again to stop. Manage these shortcuts in **Settings → Hotkeys**.

Right-click one of your own tiles in **Settings → Profiles** to duplicate or delete it.

## Automatic profiles

In **Settings → Personalize → Profiles**, open a profile and add names under
**Automatically, in these apps and sites**. Click one under **Used recently**, which
shows apps and sites OpenWhisper has seen you use since it opened, pick one from the
list, or type an app or
executable name, such as `notepad.exe`, and press Enter. For websites, use a
recognized site name such as `Gmail` from the list. OpenWhisper uses
the existing window-title recognition, so a browser tab has to identify the
site. Click a name to remove it. Save the profile. If something keeps it from
being used automatically, the page says what.

Turn on **AI cleanup**. Under **Personalize → Styles**, enable
**Know which app I'm dictating into**. The standard
recording shortcut uses the app in focus when recording starts. A recognized
site takes priority over the browser. Leave **Start Recording** on **Standard
cleanup** for automatic selection. Giving it another profile overrides app
and site rules for the normal recording shortcut, too. A dedicated profile
shortcut always uses its own profile. To move a name between profiles,
remove it from the first list before adding it to the other.

Automatic selection changes the output instructions. It keeps your speech
model, language and cleanup provider. Unmatched apps use Standard cleanup.

## Shortcuts and model choice

Profile shortcuts always toggle recording. The standard record shortcut and tray
action keep their existing toggle or push-and-hold mode.
When a recording is already running, pressing a profile shortcut stops that
recording and keeps the format chosen at its start.

Manually selected profiles run AI cleanup even when Start uses plain dictation.
They share the cleanup model configured in **Settings → AI cleanup**.
Choose **Claude Code**, **Codex**, or **OpenCode** there to use an installed,
signed-in coding agent instead of an API or local endpoint. Each agent has its
own model choice, including its default model, and uses its existing account.
It receives the text and cleanup instructions with tools disabled. Starting an
agent can take longer than a direct API request. Cancel stops the cleanup run;
an unavailable agent, timeout, or other failure keeps the original transcript.
Their output instructions replace the standard cleanup prompt. Learned rules are
optional; the profile's format takes priority over conflicting formatting rules.
Meetings use their existing settings.

To transcribe a recording you already have in a profile's format, drop the audio
file on that profile's tile.

The checkmark shows what **Start Recording** and the standard shortcut will use.
Select **Plain dictation** to turn off AI cleanup or **Standard cleanup** to turn
it on. The line below Start confirms your choice. Files dropped outside a tile
follow the standard cleanup setting.

Selecting a saved profile makes it the default for Start and the standard
shortcut. To use a profile just once, right-click its tile and choose **Record
once with this profile**. Editing or deleting a profile does
not change a recording already in progress. Duplicates start without a shortcut;
deleting a profile removes its shortcut. Deleting the default profile returns
Start to Standard cleanup, or to plain dictation when AI cleanup is off.

Finished output uses the usual copy and auto-paste settings, and can be copied
from Quick Record. **Try another style** there writes the same words again in
another profile. That version stays on screen for you to copy: it is not pasted,
and History keeps the first one. History records the profile name and retains the raw transcript
when cleanup changes it. If cleanup is unavailable or fails, the app keeps the raw
transcript and reports the formatting failure.
