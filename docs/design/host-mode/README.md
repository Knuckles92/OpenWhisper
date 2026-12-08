# Host Mode page: ten looks

An exploration of what View → Host Mode (`ui_qt/widgets/host_dashboard.py`) could look like. These are HTML mockups drawn with the app's own dark-theme colours, all showing the same sample host so they can be compared like for like.

## What was built

Options 01 to 03 are now the page's three looks, picked at the top of the page or under View → Host View. Signal flow (03) is the one it opens with; a window too narrow for the look picked falls back to the single column the page had before. These are the app itself, at Host Mode's default 1180 × 900 window, showing the same sample host as the mockups:

| Signal flow (default) | Bento deck | Constellation |
| --- | --- | --- |
| ![Signal flow in the app](built/signal-flow.png) | ![Bento deck in the app](built/bento-deck.png) | ![Constellation in the app](built/constellation.png) |

Where the app differs from its mockup, it is because the page keeps everything the single column had: the status card stays a bar across the top of the signal flow and the map (with the picker above it), MCP keeps its copy buttons in every look, and Constellation's rings flatten into ellipses in a wide, short window. The rest of this document is the exploration as it was written, before any of it was built.

### In a tile on Omarchy

Under a tiling compositor the window cannot widen itself, so a look has to fit the tile it is given. The page asks each look's own layout how wide it has to be, which follows the font and the text size, and shows the look wherever it fits. In Omarchy's font at its usual size that is from about 840 px (Signal flow), 850 px (Constellation) and 910 px (Bento deck), so all three fit a tile half of a 1920 px screen (941 px). A third of that screen (623 px) keeps the single column. These were captured on Hyprland with `scripts/qa_omarchy_ui.py`, in Tokyo Night and in Catppuccin Latte:

| | Signal flow | Bento deck | Constellation |
| --- | --- | --- | --- |
| Half a screen | ![Signal flow in a half tile](omarchy/half-tile-signal-flow.png) | ![Bento deck in a half tile](omarchy/half-tile-bento-deck.png) | ![Constellation in a half tile](omarchy/half-tile-constellation.png) |
| A light theme | ![Signal flow in a light theme](omarchy/half-tile-light-signal-flow.png) | ![Bento deck in a light theme](omarchy/half-tile-light-bento-deck.png) | ![Constellation in a light theme](omarchy/half-tile-light-constellation.png) |

| The whole screen | A third of it |
| --- | --- |
| ![Constellation in a full tile](omarchy/full-tile-constellation.png) | ![The single column in a third of the screen](omarchy/third-tile.png) |

To fit, a look says "Manage sharing and paired computers in Settings" as "Manage in Settings", a narrow Connected now row keeps the computer's name and lets its address go first, and the rows of the Bento deck keep their shares of the twelve columns however long their text is. What the looks paint themselves (the decode meter, the map and its name cards) takes Omarchy's 2 px corners, like the cards its stylesheet squares.

The single column bends to the tile in turn. It used to need about 530 px in Omarchy's font, so a narrower tile cut it off at the right, with Stop sharing, the Constellation choice and the model picker out of reach. A row that doesn't fit now puts its items under each other (`HostDashboard._fit_width`): the picker over its caption, the sharing button under the status, what a connected computer is doing under its name, and the links in Paired computers one under the other. Before and after in a 420 px tile, drawn offscreen in Noto Sans over the same sample host, then the whole page at that width:

![The single column in a 420 px tile, before and after](omarchy/narrow-tile.png)

![The whole page in a 420 px tile, before and after](omarchy/narrow-tile-whole-page.png)

The classic interface is checked the same way. There the window can widen itself when a look is picked, but one resized by hand to between 960 px and what the Bento deck needed (1005 px in Segoe UI) cut the deck off at the right; it now shows the deck from about 880 px and the single column below that. Before and after at 1000 px, then at the default 1180 px, where only the rows' shares and the link change:

![The classic Bento deck at 1000 px, before and after](classic/bento-deck-1000px.png)

![The classic Bento deck at 1180 px, before and after](classic/bento-deck-1180px.png)

![All ten options](overview.png)

## Why look at this

The page today is a single scrolling column of cards. In its default 780 × 780 window it shows the status card, the four stat tiles, Engine and Connected now. Paired computers, MCP and Recent activity are below the fold.

| Default window | Whole page |
| --- | --- |
| ![The current page at 780 × 780](screenshots/00-today-default-window.png) | ![The current page, scrolled out](screenshots/00-today-full-page.png) |

Every option below fits everything on one screen with no scrolling. They are drawn at 1180 × 780, so adopting one means raising `MAIN_WINDOW_HOST_DEFAULT_WIDTH` in `config.py` from 780 and giving the page a stacked layout for narrow windows.

## The options

Each has a live page in `options/`, a 2x screenshot in `screenshots/` and a 9-second video in `videos/`. `videos/00-tour-all-ten.mp4` runs through all ten in 50 seconds.

| # | Name | The idea | Strongest at | Weakest at |
| --- | --- | --- | --- | --- |
| 01 | [Bento deck](options/01-bento-deck.html) | Tiles sized by importance: status, right now, speed on top; computers, session, engine in the middle | Closest to today, so the least work and the least surprise | The most conventional of the ten |
| 02 | [Constellation](options/02-constellation.html) | The host in the centre, computers in orbit: inner ring is your network, outer ring is Tailscale | Seeing who is connected, how, and who is busy in one look | The map takes two thirds of the window for four computers |
| 03 | [Signal flow](options/03-signal-flow.html) | Audio in on the left, engine in the middle, results on the right | Explaining what a host does to someone new to it | Paired computers get large cards, so more than five or six would scroll |
| 04 | [Console](options/04-console.html) | Monospace status board with a client table, log tail and key hints | Density: the most facts per screen, and twelve log lines | Reads as a developer tool, unlike the rest of the app |
| 05 | [Swimlanes](options/05-swimlanes.html) | The session as a timeline, one lane per computer, "now" at the right edge | Answering "what happened while I was away" | Needs connection history the app does not keep yet |
| 06 | [Ambient](options/06-ambient.html) | One sentence readable from across the room, facts under it, a dock for actions | A host that sits in the corner on a second screen | Lowest density; pairing detail and storage move behind buttons |
| 07 | [Roster](options/07-roster.html) | Computers down the left with live state; the right side is the one you picked | Per-computer detail, which today's page has none of | Host-wide numbers shrink to a strip along the top |
| 08 | [Instruments](options/08-instruments.html) | Gauges for speed, connections and response time, lamps per computer | Glanceable health; the speed dial is the most striking single element | Gauges need a scale, and "0 to 60×" is a guess |
| 09 | [Rack](options/09-rack.html) | A rack of labelled units with status lights, grown from the page's server glyph | Character, and a natural home for every item including free pairing slots | The most stylised; eight ports is a fixed number |
| 10 | [Daylight ledger](options/10-daylight-ledger.html) | The light theme: a table of computers, a week heatmap, and a pairing code in progress | Showing the light theme and long-term stats on the main page | A table and charts are the least "at a glance" for the live state |

## What each would need from the app

Most of what is drawn is already read by the page or by the Stats window's Host tab. A few elements need data that is not kept today:

- **Requests per 15 minutes this session** (01, 03, 04, 05, 07, 08) and the **per-computer trend lines** (01, 04, 10). `HostActivity` keeps running totals and the last 60 events, not time buckets. The rows in the `host_stats` table carry timestamps, so this is a new query, not new recording.
- **Connection spans** in Swimlanes (05). Connect and disconnect are only in the 60-event list, which a busy session overruns. This needs a small per-device span log in `HostActivity`.
- **Gauge scales** in Instruments (08). The 0 to 60× and 0 to 2 s ranges are placeholders.

Already available and only needing a place on the page: uptime, live previews, storage against the quota (`HostLiveTelemetry`), the week heatmap (`HostPeriodStats.grid`), per-computer speed and failures (`DeviceActivity`).

All ten are drawable in Qt with the page's existing approach (stylesheet cards plus `QPainter` widgets like `HostBeacon`). The motion in the videos is staged the way the page's motion works now: rings while audio is decoded, a row that glows as a request lands.

## Sample data

Every option shows the same invented host: `studio-tower` sharing Parakeet TDT v3 on CUDA, four paired computers with three connected and one transcribing, 148 transcriptions in a session that started at 1:18 PM. The values are in `src/lib.py`.

## Rebuilding

```bash
cd docs/design/host-mode/src
./render.sh
```

`build.py` writes the pages in `options/` from one Python module per option (`opt01.py` … `opt10.py`) and the shared kit in `lib.py`. `render.sh` then takes the screenshots and videos. It needs Python 3, Node with Playwright, ffmpeg and the Inter font.
