"""08 · Instruments: speed, connections and response time as gauges, like a cluster you glance at."""
import math

from lib import (
    ACCENT,
    bars,
    beacon,
    BORDER,
    CLIENTS,
    CYAN,
    dot,
    EVENT_TONE,
    EVENTS,
    feed,
    HEAD,
    HOST,
    HOVER,
    icon,
    live_dot,
    MUTED,
    odometer,
    OFFLINE,
    SEC,
    SESSION_BARS,
    SUCCESS,
    WARNING,
    window,
)

CSS = """
.lamp{flex:1 1 0;min-width:0;height:54px;border-radius:9px;box-sizing:border-box;border:1px solid #3a3a3c;background:#232326;display:flex;flex-direction:column;justify-content:center;gap:1px;padding:0 10px}
.read{flex:1 1 0;min-width:0;display:flex;flex-direction:column;gap:2px;padding:0 14px;border-left:1px solid #3a3a3c}
.readv{font-size:20px;font-weight:700;color:#ffffff;line-height:1.1}
.kv{display:flex;justify-content:space-between;gap:12px;min-height:30px;align-items:center;border-bottom:1px solid #3a3a3c}
"""


def _ticks(size: int, count: int, start: float, sweep: float, color: str, inset: float, length: float) -> str:
    c = size / 2
    out = []
    for i in range(count + 1):
        a = math.radians(start + sweep * i / count)
        major = i % 5 == 0
        r1 = c - inset
        r2 = r1 - (length if major else length * 0.5)
        out.append(f'<line x1="{c + r1 * math.cos(a):.1f}" y1="{c + r1 * math.sin(a):.1f}" x2="{c + r2 * math.cos(a):.1f}" '
                   f'y2="{c + r2 * math.sin(a):.1f}" stroke="{color}" stroke-width="{1.6 if major else 1}" stroke-linecap="round" '
                   f'opacity="{1 if major else .55}"></line>')
    return "".join(out)


def _gauge(size: int, pct: float, color: str, stroke: float, ticks: int = 30, needle: bool = False) -> str:
    c = size / 2
    r = c - stroke / 2 - 2
    circ = 2 * math.pi * r
    arc = circ * 0.75
    rot = f"rotate(135 {c} {c})"
    extra = _ticks(size, ticks, 135, 270, MUTED, stroke + 10, 10)
    if needle:
        a = math.radians(135 + 270 * pct)
        extra += (f'<g style="transform-origin:{c}px {c}px;animation:ow-needle 3.2s ease-in-out infinite">'
                  f'<line x1="{c}" y1="{c}" x2="{c + (r - stroke - 26) * math.cos(a):.1f}" y2="{c + (r - stroke - 26) * math.sin(a):.1f}" '
                  f'stroke="{HEAD}" stroke-width="2.5" stroke-linecap="round"></line></g>'
                  f'<circle cx="{c}" cy="{c}" r="6" fill="{HEAD}"></circle>')
    return (f'<svg aria-hidden="true" width="{size}" height="{size}" viewBox="0 0 {size} {size}" style="display:block">'
            f'<circle cx="{c}" cy="{c}" r="{r}" fill="none" stroke="{HOVER}" stroke-width="{stroke}" stroke-dasharray="{arc:.1f} {circ:.1f}" stroke-linecap="round" transform="{rot}"></circle>'
            f'<circle cx="{c}" cy="{c}" r="{r}" fill="none" stroke="{color}" stroke-width="{stroke}" stroke-dasharray="{arc * pct:.1f} {circ:.1f}" stroke-linecap="round" transform="{rot}"></circle>'
            f'{extra}</svg>')


def _segments(size: int, total: int, lit: int, busy: int, stroke: float) -> str:
    """A ring cut into one arc per paired computer."""
    c = size / 2
    r = c - stroke / 2 - 2
    circ = 2 * math.pi * r
    gap = 10
    seg = (circ * 0.75 - gap * (total - 1)) / total
    out = []
    for i in range(total):
        color = CYAN if i < busy else (SUCCESS if i < lit else HOVER)
        offset = -(i * (seg + gap))
        out.append(f'<circle cx="{c}" cy="{c}" r="{r}" fill="none" stroke="{color}" stroke-width="{stroke}" '
                   f'stroke-dasharray="{seg:.1f} {circ:.1f}" stroke-dashoffset="{offset:.1f}" stroke-linecap="round" transform="rotate(135 {c} {c})"></circle>')
    return (f'<svg aria-hidden="true" width="{size}" height="{size}" viewBox="0 0 {size} {size}" style="display:block">'
            + "".join(out) + "</svg>")


def _dial(svg: str, size: int, value: str, unit: str, caption: str, vsize: int) -> str:
    return (f'<div class="col ac" style="width:{size}px;flex-shrink:0"><div class="rel" style="width:{size}px;height:{size}px">{svg}'
            f'<div class="col ac" style="position:absolute;left:0;right:0;top:{size * 0.56:.0f}px">'
            f'<span style="font-size:{vsize}px;font-weight:700;color:#ffffff;line-height:1;letter-spacing:-.02em">{value}</span>'
            f'<span class="tsec f12" style="margin-top:4px">{unit}</span></div></div>'
            f'<span class="cap" style="margin-top:-18px">{caption}</span></div>')


def _lamp(c: dict, online: bool) -> str:
    busy = bool(c.get("busy"))
    if busy:
        look, tone, sub = "border-color:rgba(100,210,255,.6);background:rgba(100,210,255,.12)", "tcyan", "transcribing"
    elif online:
        look, tone, sub = "border-color:rgba(48,209,88,.45);background:rgba(48,209,88,.08)", "tok", "connected"
    else:
        look, tone, sub = "", "tsec", "offline"
    extra = dot(CYAN, 7, "animation:ow-pulse 1s ease-in-out infinite") if busy else ""
    return (f'<div class="lamp" style="{look}"><span class="{"thead" if online else "tsec"} f11 w6 ell">{c["name"]}</span>'
            f'<span class="row g6 {tone} f11 w6" style="letter-spacing:.05em;text-transform:uppercase">{extra}{sub}</span></div>')


def render() -> str:
    h = HOST
    left = f"""
<div class="card col g10" style="width:240px;flex-shrink:0;padding:16px 14px">
  <div class="row g12">{beacon(48)}<div class="col g2"><h1 class="h1" style="font-size:17px">Sharing</h1>
    <span class="tok f12 w6">up {h["uptime"]}</span></div></div>
  <div class="col">
    <div class="kv"><span class="tsec f12">Engine</span><span class="thead f12 w6">{h["engine"]}</span></div>
    <div class="kv"><span class="tsec f12">Runs on</span><span class="tbody f12">{h["device"]} · {h["compute"]}</span></div>
    <div class="kv"><span class="tsec f12">Live preview</span><span class="tbody f12">Supported</span></div>
    <div class="kv"><span class="tsec f12">LAN</span><span class="tbody f11 mono">{h["lan"]}</span></div>
    <div class="kv"><span class="tsec f12">Tailscale</span><span class="tbody f12 mono">{h["ts"]}</span></div>
    <div class="kv"><span class="tsec f12">Identity</span><span class="tbody mono" style="font-size:10px">{h["ident"]}</span></div>
    <div class="kv"><span class="tsec f12">MCP</span><span class="row g6 tok f12 w6">{dot(SUCCESS, 7)}Running</span></div>
    <div class="kv" style="border-bottom:none"><span class="tsec f12">Records kept</span><span class="tbody f12">{h["stored"]} of {h["quota"]}</span></div>
  </div>
  <div class="col g8 mta">
    <button class="select"><span class="row g8"><span class="tsec">Serve</span><span class="ell">{h["engine"]}</span></span>{icon("down", 14, SEC)}</button>
    <button class="btnp" style="justify-content:center">{icon("plus", 14)}Pair a computer</button>
    <button class="btn" style="justify-content:center">{icon("power", 15)}Stop sharing</button>
  </div>
</div>"""

    dials = f"""
<div class="row jc" style="align-items:flex-end;gap:6px;margin-top:4px">
  {_dial(_segments(152, 4, 3, 1, 11), 152, "3/4", "computers", "Connected", 28)}
  {_dial(_gauge(256, 38 / 60, WARNING, 16, 30, True), 256, h["speed"], "faster than real time", "Speed", 52)}
  {_dial(_gauge(152, 554 / 2000, ACCENT, 11, 20), 152, "554", "ms per request", "Response", 28)}
</div>"""

    centre = f"""
<div class="card col grow" style="padding:16px 18px;justify-content:space-between">
  <div class="row jsb"><h2 class="title">Right now</h2><span class="tsec f12">scale 0 to 60× · 0 to 2 s</span></div>
  {dials}
  <div class="row g8">{"".join(_lamp(c, True) for c in CLIENTS)}{_lamp(OFFLINE[0], False)}</div>
  <div class="sunk col g6" style="padding:10px 14px">
    <div class="row jsb"><span class="tsec f12 w6">Requests per 15 min</span><span class="tsec f11">since {h["since"]}</span></div>
    {bars(SESSION_BARS, 548, 70, "rgba(255,159,10,.45)", 6, WARNING, 3)}
  </div>
  <div class="row" style="border-top:1px solid {BORDER};padding-top:12px;margin-left:-14px">
    <div class="read" style="border-left:none"><span class="readv">{odometer("14")}</span><span class="tsec f11">transcriptions</span></div>
    <div class="read"><span class="readv">{h["audio"]}</span><span class="tsec f11">of audio</span></div>
    <div class="read"><span class="readv">{h["previews"]}</span><span class="tsec f11">live previews</span></div>
    <div class="read"><span class="readv tbad">1</span><span class="tsec f11">failed</span></div>
    <div class="read"><span class="readv">{h["week_requests"]}</span><span class="tsec f11 nowrap">in 7 days</span></div>
  </div>
</div>"""

    right = f"""
<div class="card col g4" style="width:270px;flex-shrink:0;padding:14px 8px 8px 8px">
  <div class="row jsb" style="padding:0 8px"><h2 class="title">Recent activity</h2><span class="row g6 tsec f12">{live_dot(SUCCESS, 7)}live</span></div>
  {feed([_two_line(e) for e in EVENTS], 50, 12)}
</div>"""
    return window(f'<div class="row g12" style="height:100%;box-sizing:border-box;padding:16px;align-items:stretch">{left}{centre}{right}</div>')


def _two_line(e) -> str:
    when, kind, name, what = e
    return (f'{dot(EVENT_TONE[kind], 7, "margin:0 10px 0 8px")}<span class="col grow" style="padding-right:8px">'
            f'<span class="row jsb g8"><span class="thead f12 w6 ell">{name}</span><span class="tsec f11 nowrap">{when}</span></span>'
            f'<span class="tbody f12 ell">{what[0].upper() + what[1:]}</span></span>')
