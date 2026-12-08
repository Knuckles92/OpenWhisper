"""Shared kit for the Host Mode look explorations.

Each option is a Python function that returns an HTML fragment written with
short class names. ``build.py`` expands those classes into inline styles and
writes every option twice: as a standalone page (for a browser, screenshots
and video) and as a design-canvas artboard.

Colours are the app's dark tokens from ``ui_qt/utils/palette.py``. Secondary
text uses ``text-secondary-strong`` so it holds 4.5:1 on a card.
"""
from __future__ import annotations

import math
import re

W, H = 1180, 780
TITLE_H = 32
PAGE_H = H - TITLE_H

FONT = "Inter, 'Segoe UI', system-ui, sans-serif"
MONO = "'JetBrains Mono', ui-monospace, Menlo, Consolas, monospace"

# ---- app tokens (dark) ----
BG = "#1c1c1e"
SURFACE = "#2c2c2e"
HOVER = "#3a3a3c"
ACTIVE = "#48484a"
SUNKEN = "#232326"
BORDER = "#3a3a3c"
BORDER_SUB = "#2c2c2e"
BORDER_STRONG = "#48484a"
TEXT = "#f5f5f7"
HEAD = "#ffffff"
SOFT = "#c7c7cc"
BODY = "#d1d1d6"
SEC = "#98989d"
MUTED = "#636366"
FAINT = "#48484a"
ACCENT = "#0a84ff"
ACCENT_SOFT = "#6fb1ff"
CYAN = "#64d2ff"
SUCCESS = "#30d158"
DANGER = "#ff453a"
DANGER_SOFT = "#ff6961"
WARNING = "#ff9f0a"
PURPLE = "#bf5af2"
PURPLE_TEXT = "#d29bf5"

BASE_CSS = f"""
.win{{width:{W}px;height:{H}px;box-sizing:border-box;background:{BG};color:{TEXT};font-family:{FONT};font-size:13px;line-height:1.35;display:flex;flex-direction:column;overflow:hidden;position:relative;font-variant-numeric:tabular-nums;-webkit-font-smoothing:antialiased}}
.page{{flex:1 1 0;min-height:0;box-sizing:border-box;position:relative;overflow:hidden}}
.row{{display:flex;flex-direction:row;align-items:center}}
.rowt{{display:flex;flex-direction:row;align-items:flex-start}}
.rowb{{display:flex;flex-direction:row;align-items:baseline}}
.col{{display:flex;flex-direction:column}}
.grow{{flex:1 1 0;min-width:0;min-height:0}}
.noshrink{{flex-shrink:0}}
.mla{{margin-left:auto}}
.mta{{margin-top:auto}}
.jsb{{justify-content:space-between}}
.jc{{justify-content:center}}
.ac{{align-items:center}}
.g2{{gap:2px}} .g4{{gap:4px}} .g6{{gap:6px}} .g8{{gap:8px}} .g10{{gap:10px}} .g12{{gap:12px}} .g14{{gap:14px}} .g16{{gap:16px}} .g20{{gap:20px}} .g24{{gap:24px}}
.card{{background:{SURFACE};border:1px solid {BORDER};border-radius:14px;box-sizing:border-box;overflow:hidden}}
.sunk{{background:{SUNKEN};border:1px solid {BORDER_SUB};border-radius:10px;box-sizing:border-box}}
.p12{{padding:12px}} .p14{{padding:14px}} .p16{{padding:16px}} .p18{{padding:18px}} .p20{{padding:20px}}
.thead{{color:{HEAD}}} .tsec{{color:{SEC}}} .tbody{{color:{BODY}}} .tsoft{{color:{SOFT}}}
.tok{{color:{SUCCESS}}} .tcyan{{color:{CYAN}}} .tlink{{color:{ACCENT_SOFT}}} .twarn{{color:{WARNING}}} .tbad{{color:{DANGER_SOFT}}} .tpurple{{color:{PURPLE_TEXT}}}
.f10{{font-size:10px}} .f11{{font-size:11px}} .f12{{font-size:12px}} .f13{{font-size:13px}} .f14{{font-size:14px}} .f15{{font-size:15px}} .f17{{font-size:17px}} .f20{{font-size:20px}} .f24{{font-size:24px}} .f28{{font-size:28px}} .f34{{font-size:34px}} .f44{{font-size:44px}} .f56{{font-size:56px}}
.w5{{font-weight:500}} .w6{{font-weight:600}} .w7{{font-weight:700}}
.lh1{{line-height:1}} .lh11{{line-height:1.1}}
.ell{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.nowrap{{white-space:nowrap}}
.cap{{font-size:11px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:{SEC}}}
.title{{font-size:14px;font-weight:700;color:{HEAD};margin:0}}
.h1{{margin:0;font-size:20px;font-weight:700;color:{HEAD};line-height:1.2}}
.mono{{font-family:{MONO}}}
.rel{{position:relative}} .abs{{position:absolute}}
.badge{{font-size:11px;font-weight:600;color:{SOFT};background:{HOVER};border-radius:9px;padding:1px 8px}}
.chip{{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:{BODY};background:{SUNKEN};border:1px solid {BORDER};border-radius:8px;padding:4px 9px;white-space:nowrap}}
.btn{{font-family:inherit;font-size:13px;font-weight:600;color:{TEXT};background:{HOVER};border:1px solid {BORDER_STRONG};border-radius:9px;padding:0 14px;height:34px;display:inline-flex;align-items:center;gap:7px;cursor:pointer;white-space:nowrap}}
.btnp{{font-family:inherit;font-size:13px;font-weight:600;color:#ffffff;background:{ACCENT};border:1px solid #318dff;border-radius:9px;padding:0 14px;height:34px;display:inline-flex;align-items:center;gap:7px;cursor:pointer;white-space:nowrap}}
.btnq{{font-family:inherit;font-size:12px;font-weight:600;color:{ACCENT_SOFT};background:transparent;border:none;padding:0;display:inline-flex;align-items:center;gap:5px;cursor:pointer;white-space:nowrap}}
.select{{font-family:inherit;font-size:13px;color:{TEXT};background:{BG};border:1px solid {BORDER_STRONG};border-radius:8px;padding:0 10px;height:32px;display:flex;align-items:center;justify-content:space-between;gap:8px;cursor:pointer;box-sizing:border-box;width:100%}}
.hr{{height:1px;background:{BORDER};flex-shrink:0}}
.vr{{width:1px;background:{BORDER};align-self:stretch;flex-shrink:0}}
@keyframes ow-wave{{0%{{transform:scale(.5);opacity:.85}}100%{{transform:scale(1.7);opacity:0}}}}
@keyframes ow-ring{{0%{{transform:scale(.82);opacity:.85}}100%{{transform:scale(1.32);opacity:0}}}}
@keyframes ow-needle{{0%,100%{{transform:rotate(-5deg)}}35%{{transform:rotate(4deg)}}70%{{transform:rotate(-1.5deg)}}}}
@keyframes ow-pulse{{0%,100%{{opacity:1}}50%{{opacity:.3}}}}
@keyframes ow-eq{{0%,100%{{transform:scaleY(.22)}}50%{{transform:scaleY(1)}}}}
@keyframes ow-dash{{to{{stroke-dashoffset:-28}}}}
@keyframes ow-travel{{from{{offset-distance:0%}}to{{offset-distance:100%}}}}
@keyframes ow-breathe{{0%,100%{{transform:scale(1);opacity:.55}}50%{{transform:scale(1.07);opacity:1}}}}
@keyframes ow-spin{{to{{transform:rotate(360deg)}}}}
@keyframes ow-feed{{0%,24%{{transform:translateY(calc(var(--rowh) * -2))}}30%,59%{{transform:translateY(calc(var(--rowh) * -1))}}65%,100%{{transform:translateY(0)}}}}
@keyframes ow-new1{{0%,24%{{background-color:rgba(10,132,255,0)}}30%{{background-color:rgba(10,132,255,.22)}}50%,100%{{background-color:rgba(10,132,255,0)}}}}
@keyframes ow-new0{{0%,59%{{background-color:rgba(10,132,255,0)}}65%{{background-color:rgba(10,132,255,.22)}}85%,100%{{background-color:rgba(10,132,255,0)}}}}
@keyframes ow-roll{{0%,24%{{transform:translateY(-66.667%)}}30%,59%{{transform:translateY(-33.333%)}}65%,100%{{transform:translateY(0)}}}}
"""

LOOP = "9s"  # one pass of the staged events (two requests arrive)

# ---- sample host, used by every option ----
HOST = dict(
    name="studio-tower", lan="192.168.1.24:47821", ts="100.64.0.7", ident="7C4A-91E2-B05D-38F6",
    engine="Parakeet TDT v3", device="CUDA", compute="float16", other_model="Whisper large-v3 turbo",
    since="1:18 PM", uptime="3 h 12 min", now="4:30 PM",
    transcriptions=148, audio="52 min", speed="38×", per_request="554 ms", failed=1, previews=60,
    mcp="http://127.0.0.1:8765/mcp",
    week_words="18,420", week_requests="1,264", week_audio="6 h 40 min",
    stored="307 MB", quota="20 GB", free="412 GB",
)

CLIENTS = [
    dict(id="dana", name="Dana's MacBook Air", short="Dana", addr="100.64.0.12", via="Tailscale", kind="laptop",
         busy=True, state="Transcribing…", conn="45 min", n=96, audio="35 min", last="just now",
         paired="Sep 26", stored="412 dictations · 9 meetings", size="305 MB",
         trend=[2, 4, 3, 6, 5, 8, 7, 9, 6, 10, 12, 9, 11]),
    dict(id="desk", name="Front-desk PC", short="Front desk", addr="192.168.1.41", via="LAN", kind="desktop",
         busy=False, state="Connected 1 h 13 min", conn="1 h 13 min", n=52, audio="17 min", last="1 min ago",
         paired="Oct 27", stored="120 dictations", size="2.0 MB",
         trend=[0, 0, 3, 5, 4, 2, 6, 4, 5, 3, 7, 5, 8]),
    dict(id="travel", name="Travel ThinkPad", short="ThinkPad", addr="100.64.0.31", via="Tailscale", kind="laptop",
         busy=False, state="Connected 6 min", conn="6 min", n=0, audio="0 s", last="",
         paired="Nov 2", stored="", size="",
         trend=[0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]),
]
OFFLINE = [
    dict(id="kitchen", name="Kitchen iMac", short="Kitchen", addr="", via="LAN", kind="desktop",
         state="Seen Dec 4", paired="Nov 18", stored="", size=""),
]

# Most recent first. The first two arrive during the loop.
EVENTS = [
    ("4:30 PM", "ok", "Dana's MacBook Air", "14 s of audio, back in 410 ms"),
    ("4:29 PM", "ok", "Front-desk PC", "6.8 s of audio, back in 220 ms"),
    ("4:24 PM", "conn", "Travel ThinkPad", "connected"),
    ("4:21 PM", "ok", "Dana's MacBook Air", "42 s of audio, back in 1.1 s"),
    ("4:17 PM", "fail", "Front-desk PC", "couldn't transcribe: audio was empty"),
    ("4:14 PM", "ok", "Front-desk PC", "9.1 s of audio, back in 300 ms"),
    ("4:02 PM", "switch", "Dana's MacBook Air", "switched the engine to Parakeet TDT v3"),
    ("3:45 PM", "conn", "Dana's MacBook Air", "connected"),
    ("3:40 PM", "pair", "Travel ThinkPad", "paired over Tailscale"),
    ("3:17 PM", "conn", "Front-desk PC", "connected"),
    ("3:05 PM", "disc", "Dana's MacBook Air", "disconnected"),
    ("3:02 PM", "ok", "Dana's MacBook Air", "31 s of audio, back in 800 ms"),
    ("2:58 PM", "ok", "Dana's MacBook Air", "8.4 s of audio, back in 260 ms"),
    ("2:40 PM", "disc", "Front-desk PC", "disconnected"),
]
EVENT_TONE = {"ok": SUCCESS, "fail": DANGER, "conn": ACCENT, "pair": PURPLE, "switch": WARNING, "disc": MUTED}

# Transcriptions per 15 minutes since sharing started (13 buckets, sums to 148).
SESSION_BARS = [4, 9, 7, 12, 10, 14, 9, 13, 11, 15, 12, 17, 15]

# ---- icons: 24-unit stroke glyphs ----
_ICONS = {
    "server": '<rect x="3" y="4" width="18" height="7" rx="2"></rect><rect x="3" y="13" width="18" height="7" rx="2"></rect><path d="M7 7.5h.01M7 16.5h.01"></path>',
    "laptop": '<path d="M5 6.5A1.5 1.5 0 0 1 6.5 5h11A1.5 1.5 0 0 1 19 6.5V15H5z"></path><path d="M3 18.5h18"></path>',
    "desktop": '<rect x="3" y="4" width="18" height="12" rx="1.5"></rect><path d="M8 20h8M12 16v4"></path>',
    "cpu": '<rect x="6" y="6" width="12" height="12" rx="2"></rect><rect x="10" y="10" width="4" height="4"></rect><path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"></path>',
    "bolt": '<path d="M13 3 5 13h6l-1 8 8-10h-6z"></path>',
    "clock": '<circle cx="12" cy="12" r="9"></circle><path d="M12 7v5l3 2"></path>',
    "plus": '<path d="M12 5v14M5 12h14"></path>',
    "copy": '<rect x="8" y="8" width="12" height="12" rx="2"></rect><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"></path>',
    "down": '<path d="m6 9 6 6 6-6"></path>',
    "right": '<path d="M5 12h14M13 6l6 6-6 6"></path>',
    "wifi": '<path d="M12 18.5h.01M9.2 15.2a4 4 0 0 1 5.6 0M6.3 12.3a8 8 0 0 1 11.4 0M3.5 9.5a12 12 0 0 1 17 0"></path>',
    "shield": '<path d="M12 3 5 6v5c0 4.5 3 8 7 10 4-2 7-5.5 7-10V6z"></path>',
    "db": '<ellipse cx="12" cy="6" rx="8" ry="3"></ellipse><path d="M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"></path>',
    "activity": '<path d="M3 12h4l3-8 4 16 3-8h4"></path>',
    "alert": '<path d="M12 4 2.5 20h19zM12 10v4M12 17h.01"></path>',
    "check": '<path d="m5 12 5 5 9-10"></path>',
    "mic": '<rect x="9" y="3" width="6" height="11" rx="3"></rect><path d="M5 11a7 7 0 0 0 14 0M12 18v3"></path>',
    "terminal": '<path d="m5 8 4 4-4 4M12 16h7"></path>',
    "link": '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"></path>',
    "power": '<path d="M12 4v8M7 6.5a8 8 0 1 0 10 0"></path>',
    "chart": '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"></path>',
    "key": '<circle cx="8" cy="15" r="4"></circle><path d="m11 12 9-9M17 6l3 3M14 9l2 2"></path>',
    "min": '<path d="M6 12h12"></path>',
    "max": '<rect x="6" y="6" width="12" height="12" rx="1"></rect>',
    "close": '<path d="m6 6 12 12M18 6 6 18"></path>',
    "globe": '<circle cx="12" cy="12" r="9"></circle><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"></path>',
    "folder": '<path d="M4 7a2 2 0 0 1 2-2h4l2 2h6a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2z"></path>',
}


def icon(name: str, size: int = 16, color: str = "currentColor", sw: float = 1.75, style: str = "") -> str:
    return (f'<svg aria-hidden="true" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
            f'stroke="{color}" stroke-width="{sw}" stroke-linecap="round" stroke-linejoin="round" '
            f'style="flex-shrink:0;display:block;{style}">{_ICONS[name]}</svg>')


def dot(color: str, size: int = 8, style: str = "") -> str:
    return (f'<span aria-hidden="true" style="width:{size}px;height:{size}px;border-radius:50%;'
            f'background:{color};display:inline-block;flex-shrink:0;{style}"></span>')


def live_dot(color: str = SUCCESS, size: int = 8) -> str:
    """A status dot with one soft ring going out from it."""
    return (f'<span aria-hidden="true" style="position:relative;width:{size}px;height:{size}px;display:inline-block;flex-shrink:0">'
            f'<span style="position:absolute;inset:-4px;border-radius:50%;border:1.5px solid {color};'
            f'animation:ow-wave 2.4s ease-out infinite"></span>'
            f'<span style="position:absolute;inset:0;border-radius:50%;background:{color}"></span></span>')


def eq(color: str = CYAN, n: int = 5, h: int = 14, w: int = 3, gap: int = 2) -> str:
    """Level bars that move while a computer's audio is being decoded."""
    delays = [0, .35, .15, .5, .25, .6, .1, .45, .3, .55, .2, .4]
    bars = "".join(
        f'<span style="width:{w}px;height:{h}px;border-radius:{w}px;background:{color};transform-origin:center;'
        f'animation:ow-eq {0.9 + (i % 3) * 0.17:.2f}s ease-in-out {-delays[i % len(delays)]}s infinite"></span>'
        for i in range(n))
    return f'<span aria-hidden="true" style="display:inline-flex;align-items:center;gap:{gap}px;height:{h}px;flex-shrink:0">{bars}</span>'


def spark(values, w: int, h: int, color: str, fill: bool = True, sw: float = 1.6) -> str:
    """A small line chart, last point marked."""
    top = max(max(values), 1)
    step = w / (len(values) - 1)
    pts = [(i * step, h - 2 - (v / top) * (h - 5)) for i, v in enumerate(values)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    area = f'<polygon points="0,{h} {line} {w},{h}" fill="{color}" opacity=".14"></polygon>' if fill else ""
    lx, ly = pts[-1]
    return (f'<svg aria-hidden="true" width="{w}" height="{h}" viewBox="0 0 {w} {h}" style="display:block;flex-shrink:0;overflow:visible">'
            f'{area}<polyline points="{line}" fill="none" stroke="{color}" stroke-width="{sw}" stroke-linejoin="round" stroke-linecap="round"></polyline>'
            f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="2.4" fill="{color}"></circle></svg>')


def bars(values, w: int, h: int, color: str, gap: int = 3, last: str = "", radius: int = 2) -> str:
    """A column chart; the newest column can take its own colour."""
    top = max(max(values), 1)
    bw = (w - gap * (len(values) - 1)) / len(values)
    out = []
    for i, v in enumerate(values):
        bh = max(2, v / top * h)
        c = last if (last and i == len(values) - 1) else color
        out.append(f'<rect x="{i * (bw + gap):.1f}" y="{h - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="{radius}" fill="{c}"></rect>')
    return (f'<svg aria-hidden="true" width="{w}" height="{h}" viewBox="0 0 {w} {h}" style="display:block;flex-shrink:0">'
            + "".join(out) + "</svg>")


def ring(pct: float, size: int, stroke: float, color: str, track: str = HOVER, start: float = -90,
         sweep: float = 360, inner: str = "") -> str:
    """An arc gauge: ``pct`` of ``sweep`` degrees, starting at ``start``."""
    r = (size - stroke) / 2
    c = 2 * math.pi * r
    arc = c * sweep / 360
    rot = f'rotate({start} {size / 2} {size / 2})'
    return (f'<svg aria-hidden="true" width="{size}" height="{size}" viewBox="0 0 {size} {size}" style="display:block;flex-shrink:0">'
            f'<circle cx="{size / 2}" cy="{size / 2}" r="{r}" fill="none" stroke="{track}" stroke-width="{stroke}" '
            f'stroke-dasharray="{arc:.1f} {c:.1f}" stroke-linecap="round" transform="{rot}"></circle>'
            f'<circle cx="{size / 2}" cy="{size / 2}" r="{r}" fill="none" stroke="{color}" stroke-width="{stroke}" '
            f'stroke-dasharray="{arc * pct:.1f} {c:.1f}" stroke-linecap="round" transform="{rot}"></circle>{inner}</svg>')


def odometer(prefix: str, digits=("8", "7", "6"), style: str = "") -> str:
    """A count whose last digit steps up as the two staged requests land."""
    strip = "".join(f'<span style="display:block;height:1em;line-height:1">{d}</span>' for d in digits)
    return (f'<span style="display:inline-flex;line-height:1;{style}"><span style="line-height:1">{prefix}</span>'
            f'<span style="display:inline-block;height:1em;overflow:hidden;line-height:1">'
            f'<span style="display:block;animation:ow-roll {LOOP} cubic-bezier(.3,.9,.3,1) infinite">{strip}</span></span></span>')


def feed(rows: list[str], row_h: int, visible: int, style: str = "") -> str:
    """Recent activity: the list steps down twice per loop as requests land."""
    out = []
    for i, row in enumerate(rows[:visible + 2]):
        anim = f"animation:ow-new{i} {LOOP} linear infinite;" if i < 2 else ""
        out.append(f'<div style="height:{row_h}px;box-sizing:border-box;border-radius:7px;display:flex;align-items:center;{anim}">{row}</div>')
    return (f'<div style="height:{row_h * visible}px;overflow:hidden;{style}">'
            f'<div style="--rowh:{row_h}px;animation:ow-feed {LOOP} cubic-bezier(.2,.8,.2,1) infinite">'
            + "".join(out) + "</div></div>")


def titlebar(light: bool = False) -> str:
    """The app's own title bar, the same in every option."""
    bg, bd, fg, sec = (SURFACE, BORDER, TEXT, SEC) if not light else ("#ffffff", "#d1d1d6", "#1c1c1e", "#636366")
    menus = "".join(f'<span style="font-size:12px;color:{fg};padding:0 8px">{m}</span>' for m in ("File", "View", "Help"))
    pill_bg, pill_bd, pill_fg = (("rgba(48,209,88,.16)", "rgba(48,209,88,.45)", SUCCESS) if not light
                                 else ("rgba(36,138,61,.12)", "rgba(36,138,61,.45)", "#1d7a36"))
    buttons = "".join(
        f'<span style="width:44px;height:{TITLE_H}px;display:flex;align-items:center;justify-content:center;color:{sec}">{icon(n, 14)}</span>'
        for n in ("min", "max", "close"))
    return (f'<div style="height:{TITLE_H}px;flex-shrink:0;background:{bg};border-bottom:1px solid {bd};box-sizing:border-box;'
            f'display:flex;align-items:center;padding-left:8px;position:relative">'
            f'{menus}'
            f'<span style="position:absolute;left:0;right:0;text-align:center;font-size:13px;font-weight:600;color:{fg};pointer-events:none">OpenWhisper Host</span>'
            f'<span style="margin-left:auto;display:flex;align-items:center">'
            f'<span style="font-size:11px;font-weight:600;color:{pill_fg};background:{pill_bg};border:1px solid {pill_bd};'
            f'border-radius:11px;padding:2px 10px;margin-right:6px">Host Mode</span>{buttons}</span></div>')


def window(page_html: str, page_style: str = "", light: bool = False, win_style: str = "") -> str:
    return (f'<div class="win" style="{win_style}">{titlebar(light)}'
            f'<div class="page" style="{page_style}">{page_html}</div></div>')


def kind_icon(client: dict, size: int = 16, color: str = "currentColor") -> str:
    return icon(client.get("kind", "laptop"), size, color)


# ---- class → inline style expansion ----

_RULE = re.compile(r"\.([\w-]+)\s*\{([^{}]*)\}")
_KEYFRAMES = re.compile(r"@keyframes\s+[\w-]+\s*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}")
_TAG = re.compile(r"<([a-zA-Z][\w-]*)((?:\s+[\w:-]+(?:=\"[^\"]*\")?)*)\s*>")
_ATTR = re.compile(r"([\w:-]+)(=\"([^\"]*)\")?")


def split_css(css: str) -> tuple[dict, str]:
    """``(class → declarations, keyframes text)`` from simple one-class rules."""
    frames = "\n".join(m.group(0) for m in _KEYFRAMES.finditer(css))
    rest = _KEYFRAMES.sub("", css)
    classes = {name: body.strip().rstrip(";") for name, body in _RULE.findall(rest)}
    return classes, frames


def _merge(declarations: list[str]) -> str:
    seen: dict[str, str] = {}
    for block in declarations:
        for part in _split_decls(block):
            if ":" not in part:
                continue
            prop, value = part.split(":", 1)
            prop = prop.strip()
            seen.pop(prop, None)
            seen[prop] = value.strip()
    return "; ".join(f"{p}: {v}" for p, v in seen.items())


def _split_decls(block: str) -> list[str]:
    """Split on ``;`` outside parentheses and quotes (``path('M0 0;…')`` is rare but safe)."""
    parts, depth, quote, cur = [], 0, "", []
    for ch in block:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == ";" and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def inline(markup: str, classes: dict) -> str:
    """Replace every ``class`` with the inline style it stands for."""
    unknown = set()

    def tag(match: re.Match) -> str:
        name, raw = match.group(1), match.group(2)
        attrs = _ATTR.findall(raw)
        if not any(k == "class" for k, _, _ in attrs):
            return match.group(0)
        blocks, style, out = [], "", []
        for key, has_value, value in attrs:
            if key == "class":
                for cls in value.split():
                    if cls in classes:
                        blocks.append(classes[cls])
                    else:
                        unknown.add(cls)
            elif key == "style":
                style = value
            else:
                out.append(f'{key}="{value}"' if has_value else key)
        merged = _merge(blocks + [style])
        attrs_text = "".join(" " + a for a in out)
        return f'<{name}{attrs_text} style="{merged}">'

    result = _TAG.sub(tag, markup)
    if unknown:
        raise ValueError(f"classes with no rule: {sorted(unknown)}")
    return result


def beacon(size: int = 56, busy: bool = True, color: str = SUCCESS) -> str:
    """This computer as a small server in a lit disc; rings go out while it decodes."""
    rings = ""
    if busy:
        rings = "".join(
            f'<span style="position:absolute;inset:0;border-radius:50%;border:1.5px solid {CYAN};'
            f'animation:ow-ring 2.1s ease-out {-i * 0.7:.1f}s infinite"></span>' for i in range(3))
    return (f'<span aria-hidden="true" style="position:relative;width:{size}px;height:{size}px;flex-shrink:0;display:inline-flex;'
            f'align-items:center;justify-content:center">{rings}'
            f'<span style="position:absolute;inset:{size * 0.09:.0f}px;border-radius:50%;background:rgba(48,209,88,.16);'
            f'border:1px solid rgba(48,209,88,.5)"></span>'
            f'<span style="position:relative;color:{HEAD}">{icon("server", int(size * 0.43), HEAD, 1.6)}</span>'
            f'<span style="position:absolute;right:{size * 0.12:.0f}px;top:{size * 0.12:.0f}px;width:9px;height:9px;border-radius:50%;'
            f'background:{color};border:2px solid {BG}"></span></span>')


def avatar(client: dict, size: int = 36, busy: bool = False, online: bool = True) -> str:
    """A paired computer's glyph in a disc, ringed in cyan while it is being served."""
    edge = CYAN if busy else (BORDER_STRONG if online else BORDER)
    fg = HEAD if online else MUTED
    wave = (f'<span style="position:absolute;inset:-3px;border-radius:50%;border:1.5px solid {CYAN};'
            f'animation:ow-ring 1.8s ease-out infinite"></span>') if busy else ""
    return (f'<span aria-hidden="true" style="position:relative;width:{size}px;height:{size}px;flex-shrink:0;display:inline-flex;'
            f'align-items:center;justify-content:center;border-radius:50%;background:{HOVER if online else SUNKEN};'
            f'border:1.5px solid {edge};box-sizing:border-box">{wave}{icon(client.get("kind", "laptop"), int(size * 0.48), fg, 1.7)}</span>')


def event_row(e, time_w: int = 58, size: int = 13) -> str:
    """One Recent activity line: time, a dot in the event's colour, who and what."""
    when, kind, name, what = e
    sep = " · " if kind in ("ok", "fail") else " "
    return (f'<span style="color:{SEC};font-size:12px;flex-shrink:0;width:{time_w}px;padding-left:8px;box-sizing:content-box">{when}</span>'
            f'{dot(EVENT_TONE[kind], 7, "margin-right:10px")}'
            f'<span style="color:{BODY};font-size:{size}px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding-right:8px">'
            f'<span style="color:{HEAD};font-weight:600">{name}</span>{sep}{what}</span>')


def link_line(x1: float, y1: float, x2: float, y2: float, color: str, width: float = 1.5, dashed: bool = False) -> str:
    """A straight connector between two points of a positioned stage."""
    length = math.hypot(x2 - x1, y2 - y1)
    angle = math.degrees(math.atan2(y2 - y1, x2 - x1))
    style = "dashed" if dashed else "solid"
    return (f'<div aria-hidden="true" style="position:absolute;left:{x1:.1f}px;top:{y1:.1f}px;width:{length:.1f}px;height:0;'
            f'border-top:{width}px {style} {color};transform-origin:0 0;transform:rotate({angle:.2f}deg)"></div>')


def traveller(x1: float, y1: float, x2: float, y2: float, color: str, size: int = 6, seconds: float = 1.6,
              delay: float = 0.0) -> str:
    """A dot that runs from one point to another, over and over."""
    return (f'<span aria-hidden="true" style="position:absolute;left:0;top:0;width:{size}px;height:{size}px;border-radius:50%;'
            f'background:{color};offset-path:path(\'M {x1:.1f} {y1:.1f} L {x2:.1f} {y2:.1f}\');offset-rotate:0deg;'
            f'animation:ow-travel {seconds}s linear {-delay}s infinite"></span>')
