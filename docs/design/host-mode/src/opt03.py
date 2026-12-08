"""03 · Signal flow: audio comes in on the left, the engine works in the middle, text goes back on the right."""
from lib import (
    avatar,
    bars,
    beacon,
    BORDER_STRONG,
    CLIENTS,
    CYAN,
    dot,
    eq,
    event_row,
    EVENTS,
    FAINT,
    feed,
    HOST,
    HOVER,
    icon,
    live_dot,
    odometer,
    OFFLINE,
    PURPLE_TEXT,
    SEC,
    SESSION_BARS,
    spark,
    SUCCESS,
    SUNKEN,
    WARNING,
    window,
)

CSS = """
.node{background:#2c2c2e;border:1px solid #3a3a3c;border-radius:12px;box-sizing:border-box;padding:0 14px;display:flex;align-items:center;gap:12px;min-width:0}
.outc{background:#2c2c2e;border:1px solid #3a3a3c;border-radius:12px;box-sizing:border-box;padding:12px 16px;display:flex;flex-direction:column;justify-content:center;gap:4px;min-width:0}
.bigv{font-size:32px;font-weight:700;color:#ffffff;line-height:1;letter-spacing:-.02em}
.colh{font-size:11px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:#98989d;height:18px;display:flex;align-items:center;gap:6px}
@keyframes ow-type{0%{width:0}60%,100%{width:100%}}
"""

FLOW_H = 448  # the three columns
NODE_H = 100
GAP = 16


def _wire(w: int, pairs, tone: str) -> str:
    """Curves across a gutter, from each (y_from) to (y_to); live ones carry moving dashes."""
    out = []
    for y1, y2, state in pairs:
        d = f"M0 {y1} C {w * 0.55:.0f} {y1}, {w * 0.45:.0f} {y2}, {w} {y2}"
        if state == "live":
            out.append(f'<path d="{d}" fill="none" stroke="{tone}" stroke-opacity=".28" stroke-width="2"></path>'
                       f'<path d="{d}" fill="none" stroke="{tone}" stroke-width="2" stroke-linecap="round" stroke-dasharray="6 22" '
                       f'style="animation:ow-dash .7s linear infinite"></path>')
        elif state == "idle":
            out.append(f'<path d="{d}" fill="none" stroke="{BORDER_STRONG}" stroke-width="1.5"></path>')
        else:
            out.append(f'<path d="{d}" fill="none" stroke="{FAINT}" stroke-width="1.5" stroke-dasharray="3 5"></path>')
    return (f'<svg aria-hidden="true" width="{w}" height="{FLOW_H}" viewBox="0 0 {w} {FLOW_H}" style="display:block;flex-shrink:0">'
            + "".join(out) + "</svg>")


def _computer(c: dict, online: bool) -> str:
    busy = bool(c.get("busy"))
    if busy:
        sub = f'<span class="row g6 tcyan f12 w6">{eq(CYAN, 5, 12)}Sending audio</span>'
        edge = "border-color:rgba(100,210,255,.55)"
    elif online:
        sub = f'<span class="tsec f12 ell">Idle · {c["n"]} sent this session</span>' if c["n"] else '<span class="tsec f12">Idle · nothing sent yet</span>'
        edge = ""
    else:
        sub = f'<span class="tsec f12">Not connected · {c["state"].replace("Seen", "seen")}</span>'
        edge = f"background:{SUNKEN};border-style:dashed"
    where = f'{c["via"]} · {c["addr"]}' if online else f'Paired {c["paired"]}'
    return (f'<div class="node" style="height:{NODE_H}px;{edge}">{avatar(c, 40, busy, online)}'
            f'<div class="col grow g2"><span class="{"thead" if online else "tsec"} f14 w6 ell">{c["name"]}</span>{sub}'
            f'<span class="tsec f11 ell">{where}</span></div></div>')


def render() -> str:
    h = HOST
    ys = [NODE_H / 2 + i * (NODE_H + GAP) for i in range(4)]
    mid = FLOW_H / 2
    in_wire = _wire(64, [(ys[0], mid - 30, "live"), (ys[1], mid, "idle"), (ys[2], mid + 30, "idle"), (ys[3], mid + 60, "off")], CYAN)
    out_h = (FLOW_H - 2 * GAP) / 3
    oys = [out_h / 2 + i * (out_h + GAP) for i in range(3)]
    out_wire = _wire(64, [(mid - 24, oys[0], "live"), (mid, oys[1], "idle"), (mid + 24, oys[2], "idle")], SUCCESS)

    top = f"""
<div class="row g14" style="height:52px;flex-shrink:0">
  {beacon(44)}
  <div class="col g2"><h1 class="h1" style="font-size:18px">Sharing {h["engine"]}</h1>
    <span class="tsec f12">{h["name"]} · up {h["uptime"]}, since {h["since"]}</span></div>
  <span class="grow"></span>
  <span class="chip">{icon("wifi", 14, SUCCESS)}<span class="tsec">LAN</span>{h["lan"]}</span>
  <span class="chip">{icon("globe", 14, SUCCESS)}<span class="tsec">Tailscale</span>{h["ts"]}</span>
  <span class="chip">{icon("shield", 14, SEC)}<span class="mono f11">{h["ident"]}</span></span>
  <button class="btn">{icon("power", 15)}Stop sharing</button>
</div>"""

    computers = "".join(_computer(c, True) for c in CLIENTS) + _computer(OFFLINE[0], False)

    typed = "".join(
        f'<span style="display:block;height:6px;border-radius:3px;background:{HOVER};width:{w}%;overflow:hidden">'
        f'<span style="display:block;height:100%;border-radius:3px;background:{SUCCESS};animation:ow-type 2.4s ease-out {d}s infinite"></span></span>'
        for w, d in ((92, 0), (78, 0.3), (86, 0.6), (48, 0.9)))
    engine = f"""
<div class="card col" style="flex:1 1 0;min-width:0;height:{FLOW_H}px;padding:16px 18px;border-color:rgba(100,210,255,.45)">
  <div class="row jsb"><h2 class="title">Engine</h2><span class="row g6 tok f12 w6">{live_dot(SUCCESS, 7)}Ready</span></div>
  <span class="thead w7" style="font-size:26px;letter-spacing:-.01em;margin-top:8px">{h["engine"]}</span>
  <div class="row g6" style="margin-top:8px"><span class="chip">{icon("cpu", 14, SEC)}{h["device"]} · {h["compute"]}</span>
    <span class="chip">{icon("activity", 14, SEC)}Live preview</span></div>
  <div class="sunk col g12" style="margin-top:16px;padding:14px 16px;flex:1 1 0;min-height:0;justify-content:center">
    <div class="row jsb"><span class="tcyan f12 w6">Decoding now</span><span class="tsec f12">Dana's MacBook Air</span></div>
    <div class="row g12">
      <span class="tsec f11 noshrink" style="width:52px">audio in</span>{eq(CYAN, 30, 46, 4, 3)}
    </div>
    <div class="row g12">
      <span class="tsec f11 noshrink" style="width:52px">text out</span><div class="col g6 grow">{typed}</div>
    </div>
  </div>
  <div class="col g6" style="margin-top:14px">
    <button class="select"><span class="row g8"><span class="tsec">Serve</span>{h["engine"]}</span>{icon("down", 14, SEC)}</button>
    <span class="tsec f12">Also ready: {h["other_model"]}</span>
  </div>
</div>"""

    outs = f"""
<div class="col" style="width:300px;flex-shrink:0;gap:{GAP}px;height:{FLOW_H}px">
  <div class="outc" style="height:{out_h:.0f}px">
    <div class="row jsb"><span class="tsec f12 w6">Transcriptions</span>{bars(SESSION_BARS, 110, 28, "rgba(48,209,88,.5)", 3, SUCCESS)}</div>
    <div class="rowb g8"><span class="bigv">{odometer("14")}</span><span class="tsec f12">since {h["since"]} · <span class="tbad">1 failed</span></span></div>
  </div>
  <div class="outc" style="height:{out_h:.0f}px">
    <div class="row jsb"><span class="tsec f12 w6">Speed</span>{spark([31, 36, 34, 40, 37, 42, 35, 38, 41, 36, 39, 43, 38], 110, 26, WARNING)}</div>
    <div class="rowb g8"><span class="bigv">{h["speed"]}</span><span class="tsec f12">real time · {h["per_request"]} each</span></div>
  </div>
  <div class="outc" style="height:{out_h:.0f}px">
    <span class="tsec f12 w6">Audio handled</span>
    <div class="rowb g8"><span class="bigv">{h["audio"]}</span><span class="tsec f12">{h["previews"]} live previews</span></div>
  </div>
</div>"""

    flow = f"""
<div class="row" style="align-items:flex-start">
  <div class="col" style="width:300px;flex-shrink:0;gap:{GAP}px">{computers}</div>
  {in_wire}{engine}{out_wire}{outs}
</div>"""

    heads = f"""
<div class="row" style="height:18px;flex-shrink:0">
  <span class="colh" style="width:364px">{icon("mic", 13)}Paired computers · 3 of 4 connected
    <button class="btnq" style="margin-left:14px">{icon("plus", 13)}Pair</button></span>
  <span class="colh grow">{icon("cpu", 13)}This computer</span>
  <span class="colh" style="width:300px">{icon("check", 13)}Sent back</span>
</div>"""

    bottom = f"""
<div class="row g12" style="flex:1 1 0;min-height:0;align-items:stretch">
  <div class="card col g4 grow" style="padding:12px 8px 8px 8px">
    <div class="row jsb" style="padding:0 8px"><h2 class="title">Recent activity</h2><span class="row g6 tsec f12">{live_dot(SUCCESS, 7)}live</span></div>
    {feed([event_row(e) for e in EVENTS], 28, 4)}
  </div>
  <div class="card col jc g8" style="width:300px;flex-shrink:0;padding:12px 16px">
    <div class="row g8">{dot(SUCCESS, 8)}<span class="thead f13 w6">MCP running</span><span class="tsec f11 mono ell grow">127.0.0.1:8765</span>
      <button class="btnq" aria-label="Copy agent install prompt">{icon("copy", 14)}</button></div>
    <div class="row g8">{icon("db", 15, PURPLE_TEXT)}<span class="thead f13 w6">Records</span><span class="tsec f12 grow">{h["stored"]} of {h["quota"]}</span></div>
    <div class="row g8">{icon("chart", 15, SEC)}<span class="thead f13 w6">7 days</span><span class="tsec f12 ell grow">{h["week_requests"]} requests</span>
      <button class="btnq">Stats{icon("right", 13)}</button></div>
  </div>
</div>"""
    return window(f'<div class="col g12" style="height:100%;box-sizing:border-box;padding:14px 16px 16px 16px">{top}{heads}{flow}{bottom}</div>')
