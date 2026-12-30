# OpenWhisper plugins (beta)

A plugin is one Python file. It can change text before or after AI cleanup, respond to an [automation event](automation.md#events), or do both. For example, a plugin can add a blank line after dictation in a writing app or start a timer when a meeting begins.

Packaged releases include Python. You can run a self-contained plugin without installing Python, pip or Git. OpenWhisper does not install additional dependencies. During the beta, the plugin API may change.

## Add and manage plugins

1. Open **Settings → Automate → Plugins (beta)**.
2. Paste a public GitHub URL and choose **Add from GitHub**, or choose **Choose file…** or drop a `.py` plugin onto **Add a plugin**. A repository URL looks for `openwhisper_plugin.py` at the root of the default branch. A link to a particular Python file works too.
3. Open **Details**. Check the source, version, triggers and options. **View code** shows the installed copy. If the author publishes a SHA-256 digest through a trusted channel, compare it with the one in Details.
4. Turn on the plugin and confirm that you trust this copy. Changes apply immediately.

**An enabled plugin runs Python with your account's permissions.** It can read files, start programs and send data over the network, including transcripts. The worker isolates crashes but provides no security sandbox. The trigger list tells you when OpenWhisper calls the code. It cannot restrict what the code does once running. Only enable plugins you trust.

![Plugins (beta) shows the latest result for each plugin. The demo formatter failed on line 13.](screenshots/plugins-after.png)

Installation checks the header and Python syntax without executing the plugin. OpenWhisper saves a copy in local settings. It never polls GitHub or runs the original file in place. Approval is tied to the installed bytes. The digest identifies those bytes and makes no claim about who wrote them.

To update a plugin, note your options, choose **Details → Remove…**, then install and review the new copy. Removal deletes the local copy and options. Keep the original file if you want to reinstall it. Backups exclude plugins and their options. Restoring a backup replaces the current installation list.

## Try separate paragraphs

Open [separate_dictations.py](../examples/plugins/separate_dictations.py) on GitHub and paste its file URL into **Add a plugin**, or choose the file from your checkout. In **Details**, set **Line breaks** to 0 for unchanged text, 1 for a new line or 2 for a blank line. Choose **Save options**, then enable the plugin.

Try dictating twice in Notepad, TextEdit or one of the other listed writing apps. The plugin appends newline characters to the text itself, without pressing Enter. It also works with AI cleanup off. Action jobs, unknown apps and apps outside the list are skipped.

**Writing apps** is a comma-separated list of Windows executable names, macOS bundle IDs or Linux window classes. Turn on **Settings → Personalize → Apps & styles → Know which app I'm dictating into** for app identification. Avoid terminals and apps with terminal panes. Pasting a newline can execute a command. Keep focus in the writing app until paste finishes.

![The Separate dictations plugin with two line breaks, a custom list of writing apps and three recent runs](screenshots/plugin-details.png)

## Try dropping invented endings

Local Whisper sometimes adds words nobody said when a dictation ends in silence, a hum or noise, such as "Thank you." or "Dziękuję za uwagę". [drop_invented_endings.py](../examples/plugins/drop_invented_endings.py) removes them before AI cleanup, judging by the [scores Whisper reports](automation.md#text-filters). Add it the same way.

It guesses, so it can be wrong both ways. A confident invention stays, and badly mumbled or noisy speech can be dropped. If it judges the whole dictation invented, nothing is pasted and History keeps the words. If it drops only the ending, History has the shortened text.

**Phrases** is a comma-separated list of stock phrases, mostly English and Polish. They are dropped only when the timing or scores also look wrong, so a "Thank you" you say normally stays. It works on dictations and actions decoded by local Whisper, not on uploaded files or text reused from the live preview.

## Troubleshoot unexpected behavior

- Choose **Disable all** and repeat the action. If the problem goes away, enable plugins one at a time. Disable all clears approvals, so each plugin needs confirmation again.
- To pause plugins for one launch while keeping approvals, quit OpenWhisper and set `OPENWHISPER_DISABLE_PLUGINS=1` in its launch environment. You can still inspect and remove plugins.
- Check **Details → Recent runs this session** for the trigger, local time, outcome and duration. A plugin exception includes its source line when available. A failed filter keeps the text it received and publishes `filter.failed` with an ID of the form `plugin:example.notes`.
- The rotating `openwhisper.log` in the data folder records plugin ID, version, a digest prefix, lifecycle changes and run outcomes. Successful live previews are logged at debug level. When reporting an issue, include the plugin ID, version, trigger and whether it also happens with plugins disabled.
- The app's plugin logs exclude source, options, URLs, transcripts, plugin prints and exception messages. The `--diagnostics` report includes installed and enabled counts, safe mode for that invocation and a `plugins` failure category. Plugin code can keep its own logs independently.

## Write a plugin

Save a UTF-8 file named `openwhisper_plugin.py`. This example changes a product spelling only in dictation. The first line and closing marker delimit a JSON header. Prefix each JSON line with `# `.

```python
# /// openwhisper
# {
#   "api": 1,
#   "id": "example.spelling",
#   "name": "Product spelling",
#   "version": "1.0.0",
#   "description": "Use the preferred product spelling after cleanup.",
#   "triggers": ["after_cleanup"],
#   "options": {"preferred_name": "OpenWhisper"}
# }
# ///


def handle(request, options):
    if request["mode"] == "dictation":
        text = request["text"].replace("Open Whisper", options["preferred_name"])
        return {"text": text}
    return {}
```

For an event plugin, use `"triggers": ["meeting.started", "meeting.ended"]`. The following handler writes a local timeline without saving meeting content.

```python
def handle(request, options):
    from pathlib import Path

    with (Path.home() / "meeting-times.txt").open("a", encoding="utf-8") as log:
        log.write(f"{request['time']} {request['type']}\n")
```

### API 1

| Header field | Contract |
| --- | --- |
| `api` | Integer `1`. |
| `id` | Unique, stable ID. Start with a lowercase ASCII letter. Use lowercase letters, digits, dots, dashes or underscores, up to 64 characters. |
| `name`, `version` | Display name up to 80 characters and a version string starting with a digit, up to 32 characters. |
| `description` | Optional single line, up to 300 characters. Describe any file, program or network access. |
| `triggers` | One or more distinct filter stages or public [event names](automation.md#events). The synthetic stream gap event is excluded. |
| `options` | Optional object with up to 12 defaults. Keys start with a lowercase ASCII letter and use lowercase letters, digits or underscores, up to 40 characters. Values can be booleans, integers from −1,000,000 to 1,000,000 or single-line strings up to 1,000 characters. These become controls in Details. |
| `ranges` | Optional inclusive limits for integer options, for example `{"line_breaks": [0, 2]}`. The default must be within the range. |

Define a top-level synchronous `def handle(request, options):`. Each call starts a fresh Python worker. The arguments are dictionaries. Globals and changes to the options dictionary disappear when the call ends. Use the standard library and test in the packaged app you intend to support. Frozen builds include only the modules bundled with OpenWhisper. Installation fetches no dependencies. The worker receives a limited set of OS, account, display and path environment variables. Keep secrets out of source and options, which are stored as plain text.

**Text filters** receive the [filter request](automation.md#text-filters) with `stage` set to `before_cleanup` or `after_cleanup`. Return `{"text": "replacement"}` to replace the words, `{}` or `None` to keep the original, or `{"cancel": True}` to suppress delivery. Empty replacement text also suppresses delivery. A changed final transcript uses plain text because the original rich formatting may no longer match.

Saved Hooks run first. For spoken routing, routing then decides the destination. Plugins run in installation order, followed by filters leased over the live API. Plugin edits count as program-supplied words. Plugins skip filters on coding-agent actions unless **Send words to my coding agents** is on. Filters have up to 1.5 seconds per plugin and share the stage's 3-second budget with other filters. Keep replies under 1 MiB.

**Event handlers** receive the [event object](automation.md#events), with `type` and `data`. Return `None`. Event results do not change text. A plugin handling both kinds of request can check for `"stage" in request`. Each plugin receives its own events in order, independently of other plugins and live filters. An event call has 10 seconds. Up to 20 events wait per plugin. Overflow drops the oldest waiting event and records the loss. Disabling a plugin cancels active calls and discards queued events. A separate program it already launched may remain open.

### Share it

Each file can be up to 32 KiB. Users can install up to 16 plugins. Send the file directly or publish it in a public GitHub repository. These URL forms work with simple filenames and no query strings or fragments.

- `https://github.com/OWNER/REPO` for `openwhisper_plugin.py` at the repository root
- `https://github.com/OWNER/REPO/blob/REF/path/to/plugin.py` for a file on a branch, tag or commit
- `https://raw.githubusercontent.com/OWNER/REPO/REF/path/to/plugin.py` for the raw file

Use a commit SHA for `REF` when sharing a particular revision. Bump the version when changing behavior and document any sensitive data the plugin uses.
