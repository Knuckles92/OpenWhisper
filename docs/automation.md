# Actions, live events and hooks

OpenWhisper can do more with your words than paste them. An **action** takes
what you said and sends it somewhere: a new Claude or ChatGPT chat, your
coding agent, a running Claude Code session, a web address, a program, or
just your clipboard. Outside programs can follow what OpenWhisper does as
**live events**, start actions and recordings, and change dictated text
before it's pasted.

The automation service runs on this computer. Programs, plugins and webhooks
you enable can send events to cloud services.

- [Actions](#actions): what a hotkey or a spoken name does with your words
- [Route by voice](#route-by-voice): "Claude, …" sends the words to that action
- [Hooks](#hooks): webhooks, programs and text filters (Settings → Automate → Hooks)
- [Plugins (beta)](plugins.md) package text filters and event handlers in a shareable Python file.
- [Live API](#live-api): events, actions and recording over local HTTP
- [Events](#events): every event and its fields
- [MCP](#mcp): tools for agents, and MCP Events
- [Claude Code channel](#claude-code-channel): dictate into a running Claude Code session
- [Privacy and safety](#privacy-and-safety)

## Actions

Open **Settings → Automate → Actions**. Add an action from a preset, give it a
shortcut, and press the shortcut anywhere: OpenWhisper records like the record
hotkey (press to start, press again to stop), then hands the words to the
action instead of pasting them. Press the shortcut again while it is
recording to stop.

| Kind | What it does |
| --- | --- |
| Open a link | Opens a link with your words in it. Presets: **Ask Claude** (`claude://claude.ai/new?q={text}`, the Claude desktop app), **ChatGPT app** (`codex://new?prompt={text}`), **ChatGPT on the web** (`https://chatgpt.com/?q={text}`, not documented by OpenAI, so it may stop working). `{text}` is replaced by your words, percent-encoded. These apps only fill in the message; you press send. |
| Agent | Hands your words to Claude Code, Codex or OpenCode installed on this computer. **Open a session** starts a visible session with your words: the agent's app fills them in for you to send, while a terminal session starts working on them right away. **Quick answer** asks the agent with no tools or files and shows the answer, in the Scratchpad by default. |
| Tell my Claude Code session | Sends your words into a running Claude Code session that has the [OpenWhisper channel](#claude-code-channel). |
| Webhook | POSTs your words to a web address, signed (see [Verifying signatures](#verifying-signatures)). The reply's `"text"`, if any, can go to an output. |
| Run a program | Runs a program with your words on its standard input. Its output can go to an output. |
| Copy only | Copies your words without pasting. |
| Send to my scripts | Does nothing itself: programs following the [live events](#live-api), a [webhook](#webhooks) or a [program hook](#programs) act on the `action.ran` event, which carries your words in `text` for this kind. If nothing is listening, your words are copied instead. |

**How the words are prepared** for an action: as you said them (**Raw**: the
dictionary and snippets apply, no AI), **Cleaned up** (your normal AI
cleanup, following its on/off switch), with a **cleanup profile**, or cleaned
up and then rewritten by a **transform** such as *Prompt engineer*.

**Where an answer goes** (webhook, program and Quick answer): nowhere (a short
"done" notice), **Paste**, the **Scratchpad**, a **notice** near the pointer,
or the **clipboard**. A paste only lands in the app you started in; if you
switched apps meanwhile, the answer is copied and a notice says so. A notice
shows the start of a long answer and copies all of it. If an action you
started fails, your words are copied so nothing is lost, and the notice says
why; if its transform can't run, it gets your cleaned-up words instead and
says so. Actions a program starts over the API never touch your clipboard or
type into your apps: an answer they would paste or copy goes to the
Scratchpad, a notice doesn't copy the rest of a long answer, and **Copy
only** puts the words in the Scratchpad.

Actions that take a while (an agent's answer, a webhook, a program) keep
running after the dictation is saved, 4 at a time with up to 4 more waiting.
**Cancel** while a recording or transcription is in progress cancels only
that; pressing it again changes nothing. Press it once your words have gone
to the action, or with nothing recording, to cancel the actions still
running: those still waiting never start, and a Quick answer or a program is
stopped. One that can't be stopped (opening a link, posting to a webhook,
opening a session), or that had already finished (a program that had
exited, a Quick answer that had answered), reports what happened, but its
answer is dropped, and the notice says it was too late to stop it. The
notice comes once each Quick answer and program has stopped, within
moments. With nothing to cancel, it says so.

The **Agent hotkey** card at the top of the page sets up the action for your
installed agent in one place. **Try it** runs an action with sample words
without saving anything to History.

For sessions, **Create a new folder automatically** gives each request an
empty, persistent folder under `~/OpenWhisper Agent Tasks`. OpenWhisper
creates it and passes it to the agent; your files remain there for later
turns. Turning the option off restores your chosen working folder, or the
agent's default if none was chosen. Quick answers don't create folders.
Codex adds these folders as local projects. Its native **Don't work in a
project** option isn't exposed by the [documented app links](https://learn.chatgpt.com/docs/app/commands),
so automatic folder creation is a fallback for requests that don't need an
existing project.

Every action you dictate is saved in History as `Action · <name>`, with the
original words alongside.

### Webhook and program actions

A webhook action POSTs:

```json
{"v": 1, "action": {"id": "…", "name": "Ask Claude"}, "job_id": "…",
 "text": "the prepared words", "raw_text": "before AI cleanup, or null",
 "language": "en", "app": {"id": "notepad.exe", "name": "Notepad", "category": "docs"}}
```

Reply `{"text": "…"}` to send an answer to the action's output.

A program action gets the prepared words (UTF-8) on standard input and
`OPENWHISPER_ACTION_ID`, `OPENWHISPER_ACTION_NAME` and `OPENWHISPER_JOB_ID` in
its environment; whatever it prints is the answer. It runs without a shell or
a window, with your environment minus the API keys OpenWhisper loaded from its
own `.env`, and is stopped with everything it started after its time limit.
Processes it starts keep running after it exits, but a second later
OpenWhisper stops reading their output and writing to their input, so send
their output somewhere else.

## Route by voice

Turn on **Route by voice** on the Actions page, then either:

- set the **Route by voice** shortcut (Settings → Hotkeys): record, and your
  words go to the action they name ("ask Claude what's the capital of Peru",
  "todo: buy milk"), or are pasted when they name none; or
- turn on **Also listen to normal dictations**: a dictation that *starts* with
  an action's name or one of its spoken names is routed too.

OpenWhisper first checks in code whether the words start with an action's
name (filler words like "hey" or "okay", a name heard as separate words
like "chat gpt" or "to do", and common mishearings such as "cloud" for
"Claude" are fine), then asks **Fast judgments** (TypeSafe's Jev
model, through TypeSafe or OpenRouter) one question: which action, and which
part of the words is for it. Only a confident answer routes; anything else,
including a failure or a 1.5 s timeout, pastes your words as usual. With Route
by voice, a notice says when no action matched, or when Fast judgments
couldn't be reached in time.

Routing needs Fast judgments set up (Settings → Meeting Mode → Fast
judgments). **What is sent:** only words recorded with Route by voice, or
dictations that start with an action's name, together with each candidate
action's name, spoken names, description and kind. An action's link, address,
program, folder or arguments are never sent. Give each action a short
description ("questions for Claude", "my shopping list"): routing is more
reliable with one.

Words a program changed, or a recording a program started, go to an Agent
hotkey or Claude Code session action only with **Send words to my coding
agents**; otherwise a notice says so and, if you started it, your words are
copied.

## Hooks

For a reusable extension with its own options, see [Plugins](plugins.md).
The [separate paragraphs example](plugins.md#try-separate-paragraphs) adds
one or two line breaks after dictation in selected apps.

Open **Settings → Automate → Hooks**. Hooks are saved only in Settings; the
live API and agents can't create or change them.

### Webhooks

A webhook receives the events you choose (by default, finished dictations) as
JSON: the [event](#events) itself, one per request. Deliveries are signed
(below), retried after 1, 5 and 25 seconds on network errors, 408, 429 and 5xx
(honouring `Retry-After`), never retried on other 4xx, and never follow
redirects. Each webhook gets its events in order. **Send test** posts a
`webhook.test` event; the page lists the last deliveries.

### Programs

A program receives the event's JSON and a newline on standard input, with
`OPENWHISPER_EVENT_TYPE`, `OPENWHISPER_EVENT_ID` and `OPENWHISPER_EVENT_SEQ`
in its environment. It runs one event at a time (up to 20 more wait), without
a shell or a window, and is stopped with everything it started after its time
limit (30 s by default). Processes it starts keep running after it exits, but a second later
OpenWhisper stops reading their output and writing to their input, so send
their output somewhere else.

### Text filters

A text filter changes dictated words before they're pasted or sent to an
action: either **before AI cleanup** (the speech engine's words) or **after**
(the final text). It is a web address OpenWhisper POSTs to, or a program that
gets the same JSON on standard input and answers on standard output.

A filter registered over the API never sees words going to an Agent hotkey or
Claude Code session action unless you also allow **Send words to my coding
agents**. Words it changes count as a program's: they reach a coding agent
only with that permission, and Claude Code sees them as `origin="program"`.
With Route by voice, your saved filters run before the words are routed and
filters registered over the API after, so they see the action the words go
to (`mode` `action`, its `action_id`) and can't change which one it is.

Request:

```json
{"v": 1, "stage": "after_cleanup", "job_id": "…", "mode": "dictation",
 "action_id": null, "text": "the words", "language": "en", "app": {"id": "…", "name": "…", "category": "…"}}
```

The `app` field identifies the app in focus when recording started. It can
be `null` if **Know which app I'm dictating into** is off or the app is
unknown. Keep focus in your writing app until the paste finishes. Pasting
a newline into a terminal can run a command.

For a full local faster-whisper decode, a `before_cleanup` request may also
contain `segments`, an array of objects with `text`, `start_s` and `end_s`
(seconds from the recording start). Use adjacent segments to detect pauses.
The field is omitted when timings are unavailable (including reused
incremental/streaming results), after cleanup, or after a preceding filter
changes the words (whitespace-only edits such as paragraph breaks keep it).
Existing filters may ignore it.

Each segment also carries the scores Whisper gave it, under faster-whisper's
names: `avg_logprob` (closer to 0 is more confident), `no_speech_prob` (0 to
1), `compression_ratio` (high for repetitive text) and `temperature` (above 0
when the first attempt was rejected). A score the engine doesn't report is left
out. Whisper scores up to 30 seconds of speech at once, so neighboring segments
often share the same scores and one bad stretch can lower them for clear words.
[`drop_invented_endings.py`](../examples/plugins/drop_invented_endings.py) is
an [example plugin](plugins.md#try-dropping-invented-endings) that uses them.

**Word timings** are optional. Turn on **Send word timings** on a saved
**Before AI cleanup** filter (`"word_timestamps": true` in its settings) and
such a request also carries `words`:

```json
{"text": "First thought. Then another.",
 "segments": [{"text": "First thought. Then another.", "start_s": 0.4, "end_s": 4.9}],
 "words": [{"text": "First", "start_s": 0.4, "end_s": 0.7},
           {"text": "thought.", "start_s": 0.7, "end_s": 1.2},
           {"text": "Then", "start_s": 3.4, "end_s": 3.7},
           {"text": "another.", "start_s": 3.7, "end_s": 4.9}]}
```

- Each word's `text` includes its punctuation and appears in order in the
  request's `text`. Some languages put no spaces between words, so keep the
  whitespace from `text` instead of joining the words.
- `words` follows the same rules as `segments`: it is left out when timings
  are unavailable or incomplete, after cleanup, or once a filter changes the
  words (whitespace-only edits keep it). While it is on, every before-cleanup
  filter and plugin of that dictation receives it.
- Times are seconds from the recording start, also with voice activity
  detection on (faster-whisper maps them back to the original audio). They are
  estimates: a pause often measures a few tenths of a second shorter than it
  was, so a threshold of 0.7 s catches most pauses of about a second.
- Only dictations and actions decoded by local faster-whisper have them, not
  the Remote engine, other engines or dictations during a meeting.
- It is the same single decode, with an extra alignment step. Expect it to
  take longer, more so for long recordings. With it on, faster-whisper also
  sets segment times from the words, and on recordings over 30 seconds the
  text can differ slightly.

Reply `{"text": "new words"}` to replace them, `{}` (or HTTP 204, or nothing)
to keep them, or `{"cancel": true}` to paste nothing (the words are still
saved in History). Each filter has its own time limit (1.5 s by default, at
most 5 s) and all the filters of a stage share 3 seconds; a filter that is
slow, fails or answers badly keeps the words and publishes `filter.failed`.
Filters apply to dictations and actions, never to Command Mode, transforms or
file transcriptions. OpenWhisper starts a Program filter each time it
needs it. You don't need to keep a script running in the background.

#### Start a paragraph after a pause

To split a **single recording** at gaps of at least two seconds between
speech segments, save this as `pause_paragraphs.py`. In **Settings →
Automate → Hooks**, add a **Program** text filter, choose **Before AI
cleanup**, select your Python 3 executable and enter the full script
path as its only argument. Edit the app IDs for your writing apps.

```python
import json
import sys

req = json.load(sys.stdin.buffer)
app_id = (req.get("app") or {}).get("id", "").lower()
segments = req.get("segments") or []
reply = {}
apps = {"notepad.exe", "com.apple.textedit", "gedit"}
if req["mode"] == "dictation" and app_id in apps and len(segments) > 1:
    parts = [segments[0]["text"]]
    for left, right in zip(segments, segments[1:]):
        gap = right["start_s"] - left["end_s"]
        parts.append(("\n\n" if gap >= 2.0 else " ") + right["text"])
    reply["text"] = "".join(parts)
print(json.dumps(reply))
```

This works with AI cleanup off. A pause inside a single segment does
not create a break. Without timings the filter keeps the original text.

#### Paragraphs after a pause inside a segment (PowerShell)

Whisper often returns one segment for several sentences, pauses included.
[`examples/hooks/pause-paragraphs.ps1`](../examples/hooks/pause-paragraphs.ps1)
uses `words` to insert a blank line after a pause of at least 700 ms, and
falls back to `segments` without them. Add it as a **Program** filter,
**Before AI cleanup**, with **Send word timings** on:

- Program: `powershell.exe` (choose it from
  `C:\Windows\System32\WindowsPowerShell\v1.0`) or `pwsh.exe`.
- Arguments, one per line: `-NoProfile`, `-File`, the script's full path, and
  optionally `-MinPauseMs`, `500` (milliseconds), `-Apps`, `*`, or
  `-Log` to record the measured pauses, without the words, in
  `openwhisper-pauses.log` in the temporary folder.
- Time limit: 3000 ms, as PowerShell takes a moment to start.

If Windows blocks the script, add the lines `-ExecutionPolicy` and
`RemoteSigned` before `-File`. AI cleanup, when on, may reflow the paragraphs.

#### Separate consecutive dictations

To leave a blank line between recordings, add a **Program** text filter
under **Settings → Automate → Hooks** and choose **After AI cleanup**.
This works with AI cleanup off. The line breaks are part of the pasted
text. OpenWhisper never presses Enter for this filter.

Choose one example below. Both run once per dictation and only add line
breaks for the listed app IDs. Edit the list for your writing apps.
Keep focus in the same text field until the paste finishes. A newline
pasted into a terminal can run a command.

**Python** — Save this as `append_newlines.py`. Choose your Python 3
executable as the program and enter the full script path as its only
argument. Change `"\n\n"` to `"\n"` for a single line break.

```python
import json
import sys

req = json.load(sys.stdin.buffer)
app_id = (req.get("app") or {}).get("id", "").lower()
if req["mode"] == "dictation" and app_id in {"notepad.exe", "com.apple.textedit", "gedit"}:
    print(json.dumps({"text": req["text"] + "\n\n"}))
else:
    print("{}")
```

**Windows PowerShell** — Set the program to `powershell.exe` and paste
the following three lines into **Arguments**, one argument per line.
This version needs no script file. Change `2` to `1` for a single line break.

```text
-NoProfile
-Command
[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); $r = [Console]::In.ReadToEnd() | ConvertFrom-Json; if ($r.mode -eq 'dictation' -and $r.app.id -in 'notepad.exe','winword.exe') { @{text = $r.text + ([string][char]10 * 2)} | ConvertTo-Json -Compress } else { '{}' }
```

### Verifying signatures

Webhooks, webhook actions and MCP Events are signed with
[Standard Webhooks](https://www.standardwebhooks.com): headers `webhook-id`,
`webhook-timestamp` and `webhook-signature: v1,<base64>`, where the signature
is HMAC-SHA256 over `id.timestamp.body` keyed by the base64 part of your
`whsec_…` secret. Copy the secret from Settings. In Python:

```python
import base64, hashlib, hmac, time

def verify(secret: str, headers: dict, body: bytes, tolerance_s: int = 300) -> bool:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    msg_id, ts = headers["webhook-id"], headers["webhook-timestamp"]
    if abs(time.time() - int(ts)) > tolerance_s:
        return False
    expected = base64.b64encode(
        hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    ).decode()
    return any(
        part.startswith("v1,") and hmac.compare_digest(part[3:], expected)
        for part in headers["webhook-signature"].split()
    )
```

The [Standard Webhooks libraries](https://github.com/standard-webhooks/standard-webhooks)
do the same in other languages.

## Live API

The live API is served by the running app on the same listener as MCP. Turn
on **Settings → Automate → API & MCP**; the address is
`http://127.0.0.1:8767` by default and every request needs the page's access
token as `Authorization: Bearer <token>`. Browsers can't call it (requests with
an `Origin` header are refused). The headless `openwhisper --api` serves only
the read-only [History API](agent-api.md), not these routes.

**Permissions** (API & MCP page), checked on every request:

| Permission | Default | Allows |
| --- | --- | --- |
| Follow live events | on | `GET /v1/events`, MCP `recent_events` |
| Run actions | off | running actions, showing notices |
| Start recordings | off | starting, stopping and canceling recordings |
| Change dictated text | off | text filters registered over the API |
| Send words to my coding agents | off | with Run actions, Start recordings or Change dictated text: lets an Agent hotkey or Claude Code session action get words a program sent, a dictation it started, or words its text filter changed. Without it those words aren't sent; if you started the dictation, they're copied instead. |
| Act as Meeting Intelligence | off | lets an external MCP agent write validated `proposed` meeting cards, notes, transcript cleanup, custom reports, and post-meeting finalization while preserving human edits |

| Route | Permission | Result |
| --- | --- | --- |
| `GET /v1/live/state` | token | `recording`, `busy` (until the job is saved in History), `meeting`, `mode` and `action_id` (the action Route by voice chose, once it chose one), `job_id`, `version`, `permissions`, `listeners` |
| `GET /v1/events?types=a,b&since=<seq>` | live events | Server-Sent Events, below |
| `GET /v1/actions` | token | `{"actions": [{id, name, kind, description, spoken_names, hotkey, shaping, enabled}]}` (never links, paths or folders) |
| `POST /v1/actions/{id}/run` `{"text": "…"}` | run actions (+ coding agents for agent and channel actions) | 202 `{"job_id"}`: the words take a dictation's path without recording; 409 `busy` while too many actions are still running |
| `POST /v1/recording/start` `{"action_id"?}` | start recordings | 202 `{"job_id"}`; the dictation isn't cleaned up with the text near your cursor, even when that's on |
| `POST /v1/recording/stop`, `/cancel` | start recordings | 202 `{}`; `/cancel` cancels the recording or transcription in progress, never actions you started (422 `refused` when there is none, including once a dictation's words have gone to its action or a Cancel already reached it) |
| `POST /v1/filters` `{"url", "stage", "timeout_ms"?}` | change text | 201 lease `{id, url, stage, timeout_ms, modes, expires_at, ttl_s}` |
| `POST /v1/filters/{id}/renew`, `DELETE /v1/filters/{id}` | change text | 200 lease / 204 |
| `POST /v1/notify` `{"text", "title"?}` | run actions | 202: a short notice near the pointer |
| `GET /v1/meetings/intelligence/context` | token | compact dashboard + corrected incremental transcript + pending note/report/finalization flags for external MCP meeting intelligence |
| `POST /v1/meetings/intelligence/patch` | meeting intelligence | apply up to 25 validated `actor_type="agent"` ops (`pass_kind`: `cards`, `notes`, `polish`, `consolidation`) |
| `POST /v1/meetings/intelligence/activity` | meeting intelligence | report external agent heartbeat/activity (`label`, `kind`, `tool`, `pass_kind`, `agent_name`) |
| `POST /v1/meetings/intelligence/notes/complete` | meeting intelligence | resolve a queued `meeting.note_adjustment_requested` request |
| `POST /v1/meetings/intelligence/finalize` | meeting intelligence | complete post-meeting finalization after polish & consolidation |
| `POST /v1/meetings/intelligence/reports/submit` | meeting intelligence | publish markdown for a queued or new custom meeting report |

Errors are `{"error": {"code", "message"}}`: 401 without a valid token, 403
`permission_denied` (the message says which switch to turn on), 404
`not_found`, 409 `busy`, 413 `request_too_large`, 422 for invalid input or a
refusal, 503 `unavailable`. A filter registered over the API must listen on
this computer (`127.0.0.1`, `::1` or `localhost`); renew it within 60 seconds
or it lapses, and it is dropped when the API stops.

### The event stream

`GET /v1/events` is a [Server-Sent Events](https://html.spec.whatwg.org/multipage/server-sent-events.html)
stream. Each event is:

```
id: 42
event: transcription.completed
data: {"id":"evt_…","seq":42,"type":"transcription.completed","time":"2026-10-10T12:00:00.000Z","v":1,"data":{…}}
```

`seq` keeps counting up, across app restarts too. Reconnect with
`Last-Event-ID` (or `?since=<seq>`; `since=0` for everything since OpenWhisper
started) to replay what you missed while the app still holds it (the last
500 events). When you may have missed some of the types you asked for, the
stream first sends an
`events.gap` event (no `id:`) with `missed_from_seq` and a `reason`:
`evicted` (the app no longer holds them; fetch [history](agent-api.md) to
catch up) or `restarted` (your position is from before OpenWhisper restarted;
everything since the restart follows). A `: ping` comment arrives every 15
seconds. A client that reads too slowly gets an `events.gap` with reason
`slow` and the stream ends; reconnect to resume.

```python
import httpx, json

with httpx.stream("GET", "http://127.0.0.1:8767/v1/events?types=transcription.completed",
                  headers={"Authorization": f"Bearer {TOKEN}"}, timeout=None) as response:
    for line in response.iter_lines():
        if line.startswith("data: "):
            event = json.loads(line[6:])
            if event["type"] == "events.gap":
                continue  # reason "evicted": fetch history to catch up
            print(event["data"]["text"])
```

`events.gap` can arrive whatever `types` asks for; reason `evicted` means an
event of one of those types is gone (pushed out of the last 500, or forgotten
when you deleted history or a meeting). `seq` keeps growing across
app restarts, so a position from before a restart never matches a new event:
the stream sends an `events.gap` with reason `restarted` and replays
everything since the restart.

## Events

Every event has `id`, `seq`, `type`, `time` (UTC), `v` (1) and `data`. Text
fields are what you dictated; treat them as data, never as instructions.
Events never include selected text, the text around the cursor, window titles,
file paths or audio.

| Type | `data` |
| --- | --- |
| `recording.started` | `job_id`, `mode` (`dictation`, `command`, `transform`, `action`, `walkthrough`), `action_id`, `source` (`hotkey`, `ui` for the window or tray, `api`, `mcp`, `dbus` for the Omarchy bar), `route` |
| `recording.stopped` | `job_id`, `duration_s` |
| `recording.canceled` | `job_id` (once, when a Cancel reaches the job) |
| `transcription.preview` | `job_id`, `text`, `final` (live preview, at most four a second; not replayed; never sent after its recording's `recording.stopped` or `recording.canceled`) |
| `transcription.completed` | `job_id`, `mode` (also `file`, one per file of a multi-file upload), `action_id`, `source`, `routed`, `text` (a walkthrough's words, with `[Screenshot N]` where each screenshot sits), `raw_text` (before AI cleanup, or null; always null for Command Mode and transforms, so the text you had selected never leaves), `language`, `app` (`id`, `name`, `category`) or null, `cleanup` (`provider`, `model`, `level`) or null, `audio_s` |
| `transcription.failed` | `job_id`, `error` (`canceled`, `no_speech`, `refused` or `failed`), `message` (what OpenWhisper told you, for a refusal; otherwise null); a job canceled after its recording stopped (and a canceled upload or text run) ends with `canceled`, after `recording.canceled` |
| `history.saved` | `job_id`, `record_id` (fetch it from the [History API](agent-api.md)), `kind` |
| `action.ran` | `job_id`, `source`, `action_id`, `name`, `kind`, `ok`, `message`, `output` (where an answer went), and `text` for Send to my scripts; a run canceled too late to stop (or already finished) reports what really happened, with `output` `none` |
| `channel.message` | `job_id`, `source`, `origin` (`dictated`, or `program` when a program sent or changed the words), `action_id`, `text`, `app` |
| `route.decided` | `job_id`, `action_id` or null, `confidence`, `fallback` |
| `filter.failed` | `filter_id`, `name`, `stage`, `reason` |
| `meeting.started` | `meeting_id`, `title` |
| `meeting.paused` | `meeting_id` |
| `meeting.resumed` | `meeting_id` |
| `meeting.ended` | `meeting_id`, `status` |
| `meeting.finalized` | `meeting_id`, `status`, `ok` |
| `meeting.segments` | `meeting_id`, `items` (`segment_id`, `speaker`, `text`, `start_s`, `end_s`) |
| `meeting.voice_command` | `meeting_id`, `command` |
| `meeting.human_guidance` | `meeting_id`, `kind`, `entity`, `item_id`, `text` |
| `meeting.note_adjustment_requested` | `meeting_id`, `request_id`, `text` |
| `meeting.redecoded` | `meeting_id`, `segment_count`, `removed_count` |
| `meeting.finalization_ready` | `meeting_id`, `want_polish`, `want_report`, `redecoded`, `timeout_s` |
| `meeting.custom_report_requested` | `meeting_id`, `report_id`, `request` |

## MCP

Agents connected over [MCP](mcp.md) get these tools as well, gated by the same
permissions: `get_live_state`, `list_actions`, `run_action`,
`start_dictation`, `stop_dictation`, `cancel_dictation`, `recent_events` and
`notify_user`. `cancel_dictation` cancels only a recording or transcription
in progress that no Cancel has reached yet (not once its words have gone to
an action), never your running actions.

**MCP Events** (preview, off by default; API & MCP page) implements the
[MCP Events draft](https://github.com/modelcontextprotocol/experimental-ext-triggers-events)
the way ChatGPT uses it: an agent lists events with `events/list`, subscribes
with `events/subscribe` (a webhook address and a `whsec_` secret it chooses)
and unsubscribes with `events/unsubscribe`. OpenWhisper checks the address
with a signed challenge before sending anything, then posts each matching
event signed with the agent's secret. Addresses must use https, or http on
this computer only. An agent on another computer (over Tailscale) can't send
events to this computer, including its Tailscale address, or to your local
network. Its events stop while **Allow agents over Tailscale** is off, and a
failed check or delivery tells it only that it failed (`challenge_failed`,
`delivery_failed`), not why. Subscriptions expire unless the agent refreshes them, and
**Clear** on the API & MCP page removes them all. Agents in the cloud can only
subscribe if they can reach this computer, which OpenWhisper never sets up.

With MCP Events on, a connected agent chooses the web address its events go
to, and that address receives what the events carry, including the words you
dictate. Turn it on only for agents you trust with your dictation.

## Claude Code channel

A [channel](https://code.claude.com/docs/en/channels) lets OpenWhisper send
your words into a Claude Code session that is already running (research
preview).

1. Turn on **API & MCP**. To let Claude answer near your pointer, also allow
   **Run actions**.
2. Copy the `.mcp.json` entry from **API & MCP → Claude Code channel** into
   the `.mcp.json` of the project you'll work in. It starts
   `OpenWhisper --channel` and holds no token. Add it only to projects you
   start with the channel flag: a session that loads it without the flag
   counts as listening but drops your messages.
3. In that project, run
   `claude --dangerously-load-development-channels server:openwhisper` and
   confirm the prompts.
4. Add an action of kind **Tell my Claude Code session** and give it a
   shortcut. Your words arrive in the session as a
   `<channel source="openwhisper" origin="dictated" …>` message; Claude can
   answer with its `reply` tool. A program can send words there too, through
   the live API or MCP, only if you also allow **Send words to my coding
   agents**; those arrive with `origin="program"`, so Claude knows they aren't
   your own request. So do your own words when a program's text filter
   changed them, and dictations a program started.

The channel reconnects by itself when OpenWhisper restarts. It needs a
claude.ai login or a Console API key, doesn't work with `claude -p`, and
Team or Enterprise organisations must allow channels.

## Privacy and safety

- Everything listens on `127.0.0.1` (plus your Tailscale address only if you
  turned that on for MCP), behind the access token.
- Running actions, starting recordings, changing dictated text and sending
  words to your coding agents are each off until you allow them, and are
  checked on every request. Following live events is on, the same trust as
  reading history.
- With MCP Events on, a connected agent chooses where its events are sent;
  see [MCP](#mcp).
- Deleting a dictation, clearing history or deleting a meeting also clears the
  events held for replay.
- Plugins, programs, webhooks, saved filters and actions are created only in Settings.
  The API and agents can list and run actions, but never add a program or
  webhook, change an action's address or turn on a permission.
- Dictated words reach programs on standard input, links percent-encoded,
  and terminals as a single, quoted argument, never through a shell. Events
  never carry the text you had selected for Command Mode or a transform.
- Actions and recordings a program starts never read the text near your
  cursor or the text you have selected; they only learn which app you're in.
- Programs, terminals and agents start with your own environment, without
  the API keys OpenWhisper loaded from its `.env` (however the file spells
  them, and even after you change or remove them there; a variable already
  set to the file's value when OpenWhisper starts counts as loaded from it,
  so only a value of your own is passed on) or the folders it adds to `PATH`
  for itself. On Windows, links open through Explorer, so their apps start
  as they would from a link you click. If Windows doesn't answer within 30
  seconds, the action says so and the link isn't opened.
- On Windows, OpenWhisper can't tell whether a link's app started: Explorer
  reports no errors back. An action reports the link as opened once Windows
  has taken it, even if the app then fails or you decline its elevation
  prompt; only a link no app is registered for is reported as missing, and
  web links always count as opened.
- Restoring a backup turns every webhook, program, filter, and webhook,
  program and agent action off, along with every permission except following
  live events, and MCP Events. Secrets live in your system's credential store, never in
  backups.
- Route by voice sends words to TypeSafe or OpenRouter only as described in
  [Route by voice](#route-by-voice).
