"""07 · Roster: every computer down the left with its live state; pick one to see what it has asked for."""
from lib import (
    avatar,
    bars,
    beacon,
    BORDER,
    CLIENTS,
    CYAN,
    dot,
    eq,
    EVENT_TONE,
    EVENTS,
    feed,
    HOST,
    HOVER,
    icon,
    live_dot,
    MUTED,
    odometer,
    OFFLINE,
    PURPLE,
    SEC,
    SUCCESS,
    SURFACE,
    window,
)

CSS = """
.item{display:flex;align-items:center;gap:10px;height:54px;padding:0 10px;border-radius:10px;box-sizing:border-box;min-width:0;font-family:inherit;background:transparent;border:1px solid transparent;width:100%;text-align:left;cursor:pointer;color:inherit}
.sech{font-size:11px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:#98989d;padding:12px 10px 6px 10px}
.tile{background:#2c2c2e;border:1px solid #3a3a3c;border-radius:12px;box-sizing:border-box;padding:12px 14px;display:flex;flex-direction:column;gap:3px;min-width:0}
.tilev{font-size:26px;font-weight:700;color:#ffffff;line-height:1.05;letter-spacing:-.01em}
.kv{display:flex;justify-content:space-between;gap:12px;height:28px;align-items:center;border-bottom:1px solid #3a3a3c}
"""


def _item(c: dict, online: bool, selected: bool = False) -> str:
    busy = bool(c.get("busy"))
    if busy:
        sub, right = "Transcribing…", eq(CYAN, 4, 14)
    elif online:
        sub = f'Idle · {c["n"]} this session' if c["n"] else "Idle · nothing yet"
        right = dot(SUCCESS, 8)
    else:
        sub, right = c["state"], dot(MUTED, 8)
    look = "background:rgba(10,132,255,.20);border-color:rgba(10,132,255,.55)" if selected else ""
    pressed = ' aria-pressed="true"' if selected else ""
    return (f'<button class="item" style="{look}"{pressed}>{avatar(c, 34, busy, online)}<span class="col grow">'
            f'<span class="{"thead" if online else "tsec"} f13 w6 ell">{c["name"]}</span>'
            f'<span class="{"tcyan w6" if busy else "tsec"} f11 ell">{sub}</span></span>{right}</button>')


def render() -> str:
    h = HOST
    dana = CLIENTS[0]
    rail = f"""
<div class="col" style="width:290px;flex-shrink:0;background:#161618;border-right:1px solid {BORDER};padding:10px;box-sizing:border-box">
  <button class="item" style="height:60px">{beacon(38)}<span class="col grow"><span class="thead f13 w6">This computer</span>
    <span class="tok f11 w6">Sharing · up {h["uptime"]}</span></span>{icon("right", 14, SEC)}</button>
  <span class="sech">Connected · 3</span>
  {_item(CLIENTS[0], True, True)}{_item(CLIENTS[1], True)}{_item(CLIENTS[2], True)}
  <span class="sech">Paired, not connected · 1</span>
  {_item(OFFLINE[0], False)}
  <span class="grow"></span>
  <div class="row g8 sunk" style="height:36px;padding:0 10px;margin-bottom:8px">{dot(SUCCESS, 8)}<span class="thead f12 w6">MCP running</span>
    <span class="tsec f11 mono ell grow">127.0.0.1:8765</span>
    <button class="btnq" aria-label="Copy agent install prompt">{icon("copy", 14)}</button></div>
  <button class="btnp" style="justify-content:center">{icon("plus", 14)}Pair a computer</button>
</div>"""

    strip = f"""
<div class="row g12" style="height:54px;flex-shrink:0;padding:0 20px;border-bottom:1px solid {BORDER};background:{SURFACE}">
  {live_dot(SUCCESS, 9)}<span class="thead f14 w7 nowrap">Sharing {h["engine"]}</span>
  <span class="chip">{icon("wifi", 14, SUCCESS)}{h["lan"]}</span>
  <span class="grow"></span>
  <span class="row g6 tbody f12 nowrap"><span class="thead w7">{odometer("14")}</span>served</span>
  <span class="tbody f12 nowrap"><span class="thead w7">{h["speed"]}</span> real time</span>
  <span class="tbad f12 w6 nowrap">1 failed</span>
  <button class="btn" style="height:32px">{icon("power", 15)}Stop sharing</button>
</div>"""

    mine = [e for e in EVENTS if e[2] == dana["name"]]
    rows = [(f'<span class="tsec f12 noshrink" style="width:58px;padding-left:8px">{when}</span>'
             f'{dot(EVENT_TONE[kind], 7, "margin-right:10px")}<span class="tbody f13 ell">{what[0].upper() + what[1:]}</span>')
            for when, kind, _name, what in mine]

    detail = f"""
<div class="col g16" style="padding:20px;flex:1 1 0;min-height:0;box-sizing:border-box">
  <div class="row g16">
    {avatar(dana, 58, True)}
    <div class="col g4 grow">
      <div class="row g12"><h1 class="h1" style="font-size:24px">{dana["name"]}</h1>
        <span class="row g6 tcyan f12 w6" style="background:rgba(100,210,255,.10);border:1px solid rgba(100,210,255,.40);border-radius:12px;padding:3px 10px">{eq(CYAN, 5, 12)}Transcribing…</span></div>
      <span class="tsec f13">Over Tailscale from {dana["addr"]} · connected {dana["conn"]} · paired {dana["paired"]}</span>
    </div>
    <button class="btnq">Manage in Settings{icon("right", 13)}</button>
  </div>
  <div style="display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px">
    <div class="tile"><span class="tilev">{dana["n"]}</span><span class="tsec f12">transcriptions this session</span></div>
    <div class="tile"><span class="tilev">{dana["audio"]}</span><span class="tsec f12">of audio</span></div>
    <div class="tile"><span class="tilev">41×</span><span class="tsec f12">faster than real time</span></div>
    <div class="tile"><span class="tilev">0</span><span class="tsec f12">failed</span></div>
  </div>
  <div class="row g12" style="flex:1 1 0;min-height:0;align-items:stretch">
    <div class="col g12 grow">
      <div class="card col g8" style="padding:14px 16px">
        <div class="row jsb"><h2 class="title">Requests this session</h2><span class="tsec f12">per 15 min · since {h["since"]}</span></div>
        {bars(dana["trend"], 506, 128, "rgba(100,210,255,.45)", 6, CYAN, 3)}
        <div class="row jsb tsec f11"><span>{h["since"]}</span><span>2:30</span><span>3:30</span><span>now</span></div>
      </div>
      <div class="card col g4 grow" style="padding:12px 8px 8px 8px">
        <h2 class="title" style="padding:0 8px">From this computer</h2>
        {feed(rows, 31, 5)}
      </div>
    </div>
    <div class="col g12" style="width:300px;flex-shrink:0">
      <div class="card col" style="padding:12px 16px 6px 16px">
        <h2 class="title" style="margin-bottom:4px">Connection</h2>
        <div class="kv"><span class="tsec f12">Network</span><span class="tbody f12">Tailscale</span></div>
        <div class="kv"><span class="tsec f12">Address</span><span class="tbody f12 mono">{dana["addr"]}</span></div>
        <div class="kv"><span class="tsec f12">Connections</span><span class="tbody f12">2</span></div>
        <div class="kv" style="border-bottom:none"><span class="tsec f12">Last request</span><span class="tbody f12">just now</span></div>
      </div>
      <div class="card col g8 grow" style="padding:12px 16px">
        <div class="row jsb"><h2 class="title">Kept on this host</h2><span class="tpurple f12 w6">{dana["size"]}</span></div>
        <div style="height:6px;border-radius:3px;background:{HOVER};overflow:hidden"><div style="width:9%;height:100%;border-radius:3px;background:{PURPLE}"></div></div>
        <div class="col">
          <div class="kv"><span class="tsec f12">Dictations</span><span class="tbody f12">412</span></div>
          <div class="kv"><span class="tsec f12">Meetings</span><span class="tbody f12">9</span></div>
          <div class="kv" style="border-bottom:none"><span class="tsec f12">Allowed for all computers</span><span class="tbody f12">{h["quota"]}</span></div>
        </div>
        <button class="btnq mta">{icon("folder", 14)}Storage &amp; folders</button>
      </div>
    </div>
  </div>
</div>"""
    return window(f'<div class="row" style="height:100%;align-items:stretch">{rail}<div class="col grow">{strip}{detail}</div></div>')
