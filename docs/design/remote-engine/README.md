# Remote engine page: four layouts

An exploration of what Settings → Dictation → Remote engine (`ui_qt/dialogs/settings_remote.py`) could look like. Layout A is now the page (see [What was built](#what-was-built)). The mockups are HTML drawn in the app's dark colours at the Settings window's shape (1040 × 760). Open [`prototype.html`](prototype.html) in a browser to click through them.

![Today and layout A](before-after.png)

## What was built

These are the app itself with the mockups' sample host:

| Using a host | Being the host |
| --- | --- |
| ![Using a host in the app](built/client.png) | ![Being the host in the app](built/host.png) |

It differs from the mockup in a few places. The two tabs stay across the top of the page, because each says what is happening on its side. The records row keeps its counts and actions in view instead of behind a link. Managing MCP asks for confirmation. In a narrow tile the switches move under their labels and the permissions become one column.

## What was hard about the page before

- **The host side is 14 equal cards**, 13 without Tailscale ([the whole page](screenshots/today-host-full-page.png)). Paired computers, the part people come back for, are last.
- **One decision has four kinds of control.** Which computer does a job is a button for dictation and meetings, a switch for AI features, a badge for speech and a three-way picker for records.
- **"Use for dictation" doesn't say whether it is already on.**
- **The loudest thing on the host page is Remove**, a solid red button on every paired computer.
- **Pairing is offered in two places** on the host: an invite link card near the top, a pairing code in the last card.

## The layouts

| | Idea | Strongest at | Weakest at |
| --- | --- | --- | --- |
| **A. Routing board** ([video](videos/a-routing-board.mp4)) | One row per job, one switch: this computer or the host | Answering "what runs where" at a glance | Assumes one host at a time, as the app does now |
| **B. Computers** ([video](videos/b-computers.mp4)) | One list of every computer, no tabs; pick one for its detail | A computer that both uses a host and is one; growing to several hosts | Two columns are tight in a narrow window |
| **C. Tidy list** ([video](videos/c-tidy-list.mp4)) | Today's tiles cut to one line each, rare settings folded | Least work, least surprise | Permissions are one click further away |
| **D. Patch bay** ([video](videos/d-patch-bay.mp4)) | Drag a cable from a job to a computer | Showing the idea to someone new | Most custom painting; needs its own keyboard and screen reader work |

[All four in one video](videos/00-all-four.mp4) (81 seconds).

![All four layouts](overview.png)

**Recommended: A.** It removes the most confusion and only needs rows, segmented switches and the existing link glyph.

## Where today's controls go in A

| Today | In A |
| --- | --- |
| Use for dictation, Use for meetings, AI capability switches, Where records are kept | One row each under "Which computer does each job?" |
| Manage host models, Rename, Forget, Refresh capabilities | The host's ⋯ menu |
| Move, copy or bring back records | "Existing records" on the Records row |
| Invite link, QR, pairing code | "Add a computer" |
| Five AI switches, manage models, keep records, manage MCP | "What they can use, besides speech" |
| Rename, Remove, Host storage & folders, Recover stored records | Each computer's ⋯ menu |
| Port, identity, Tailscale trust, cached installers | "Connection", folded |

Turning on "MCP server and its token" gives paired computers a token that reads every saved record on the host. That warning is a paragraph on the page today; a one-line switch needs to show it as a confirmation instead.

## Not drawn yet

The host going offline, the macOS Keychain retry, firewall and VPN notes on the host, record transfer progress, revoking an invite link, the Client-only edition, the light theme, and narrow windows.

## Rebuilding

```bash
docs/design/remote-engine/src/render.sh
```

The sample computers and numbers are invented. The `today-*.png` files are the app itself with the same sample host.
