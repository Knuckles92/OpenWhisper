"""01 · Bento deck: everything on one screen, in tiles sized by importance."""
from lib import (
    ACCENT,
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
    SESSION_BARS,
    spark,
    SUCCESS,
    WARNING,
    window,
)

CSS = """
.tile{background:#2c2c2e;border:1px solid #3a3a3c;border-radius:14px;box-sizing:border-box;overflow:hidden;padding:14px 16px;display:flex;flex-direction:column;min-width:0;min-height:0}
.big{font-size:40px;font-weight:700;color:#ffffff;line-height:1;letter-spacing:-.02em}
.crow{background:#232326;border:1px solid #2c2c2e;border-radius:10px;box-sizing:border-box;padding:0 12px;height:66px;display:flex;align-items:center;gap:12px}
.prow{height:38px;display:flex;align-items:center;gap:10px;border-bottom:1px solid #3a3a3c;box-sizing:border-box}
.mini{background:#2c2c2e;border:1px solid #3a3a3c;border-radius:12px;box-sizing:border-box;padding:10px 14px;display:flex;flex-direction:column;justify-content:center;gap:4px;min-width:0;flex:1 1 0}
"""


def _client_row(c: dict) -> str:
    stats = (f'{c["n"]} transcriptions · {c["audio"]} ' if c["n"] else "Nothing transcribed yet")
    if c["busy"]:
        state = f'<span class="row g6 tcyan f12 w6 nowrap">{eq(CYAN, 5, 14)}Transcribing…</span>'
    else:
        state = f'<span class="tsec f12 nowrap">{c["conn"]}</span>'
    return (f'<div class="crow">{avatar(c, 36, c["busy"])}'
            f'<div class="col grow g2"><span class="thead f14 w6 ell">{c["name"]}</span>'
            f'<span class="tsec f12 ell">{stats}</span></div>'
            f'{spark(c["trend"], 60, 22, CYAN if c["busy"] else MUTED) if c["n"] else ""}'
            f'<div class="col noshrink g2" style="align-items:flex-end;min-width:104px">{state}'
            f'<span class="tsec f11 nowrap">{c["via"]} · {c["addr"]}</span></div></div>')


def _event_row(e) -> str:
    when, kind, name, what = e
    sep = " · " if kind in ("ok", "fail") else " "
    return (f'<span class="tsec f12 noshrink" style="width:58px;padding-left:8px">{when}</span>'
            f'{dot(EVENT_TONE[kind], 7, "margin-right:10px")}'
            f'<span class="tbody f13 ell"><span class="thead w6">{name}</span>{sep}{what}</span>')


def _paired_row(c: dict, online: bool, last: bool) -> str:
    detail = c["stored"] and f'keeps {c["stored"]}' or f'Paired {c["paired"]}'
    status = ('<span class="tok f12 w6 nowrap">Connected</span>' if online
              else f'<span class="tsec f12 nowrap">{c["state"]}</span>')
    border = "border-bottom:none" if last else ""
    return (f'<div class="prow" style="{border}">{dot(SUCCESS if online else MUTED, 7)}'
            f'<span class="thead f13 w6 nowrap">{c["name"]}</span>'
            f'<span class="tsec f12 ell grow">{detail}</span>{status}</div>')


def render() -> str:
    h = HOST
    status = f"""
<div class="tile" style="grid-column:span 6;background:rgba(48,209,88,.08);border-color:rgba(48,209,88,.40);gap:12px">
  <div class="row g14">
    {beacon(56)}
    <div class="col grow g2">
      <h1 class="h1">Sharing {h["engine"]}</h1>
      <span class="tbody f13">{h["name"]} · up {h["uptime"]}, since {h["since"]}</span>
    </div>
    <button class="btn">{icon("power", 15)}Stop sharing</button>
  </div>
  <div class="row g8" style="flex-wrap:wrap">
    <span class="chip">{icon("wifi", 14, SUCCESS)}<span class="tsec">LAN</span>{h["lan"]}</span>
    <span class="chip">{icon("globe", 14, SUCCESS)}<span class="tsec">Tailscale</span>{h["ts"]}</span>
  </div>
  <span class="row g6 tsec f12 mta">{icon("shield", 14, SEC)}Identity <span class="mono f11 tbody">{h["ident"]}</span>
    <span>· Tailscale sign-ins pair without a code</span></span>
</div>"""

    now = f"""
<div class="tile" style="grid-column:span 3;gap:8px">
  <span class="cap">Right now</span>
  <div class="rowb g8"><span class="big">3</span><span class="tsec f13">of 4 paired computers connected</span></div>
  <div class="row g8 mta" style="background:rgba(100,210,255,.10);border:1px solid rgba(100,210,255,.35);border-radius:9px;padding:7px 10px">
    {eq(CYAN, 6, 16)}<span class="tcyan f12 w6 ell">Transcribing for Dana's MacBook Air</span>
  </div>
</div>"""

    speed = f"""
<div class="tile" style="grid-column:span 3;gap:8px">
  <div class="row jsb"><span class="cap">Speed</span><span class="tsec f11">last 13 requests</span></div>
  <div class="rowb g8"><span class="big">{h["speed"]}</span><span class="tsec f13">faster than real time</span></div>
  <div class="row g12 mta">
    <span class="tbody f12 nowrap"><span class="thead w6">{h["per_request"]}</span> per request</span>
    <span class="grow"></span>{spark([31, 36, 34, 40, 37, 42, 35, 38, 41, 36, 39, 43, 38], 96, 30, WARNING)}
  </div>
</div>"""

    clients = f"""
<div class="tile" style="grid-column:span 5;gap:8px">
  <div class="row g8"><h2 class="title">Connected now</h2><span class="badge">3</span></div>
  {"".join(_client_row(c) for c in CLIENTS)}
</div>"""

    session = f"""
<div class="tile" style="grid-column:span 4;gap:10px">
  <div class="row jsb"><h2 class="title">This session</h2><span class="tsec f12">since {h["since"]}</span></div>
  <div class="rowb g8">{odometer("14", style="font-size:40px;font-weight:700;color:#ffffff;letter-spacing:-.02em")}
    <span class="tsec f13">transcriptions served</span></div>
  <div class="col g4">
    {bars(SESSION_BARS, 340, 78, "rgba(10,132,255,.55)", 5, ACCENT, 3)}
    <div class="row jsb tsec f11"><span>{h["since"]}</span><span>per 15 min</span><span>now</span></div>
  </div>
  <div class="row mta" style="border-top:1px solid {BORDER};padding-top:10px">
    <div class="col grow"><span class="thead f15 w7">{h["audio"]}</span><span class="tsec f11">of audio</span></div>
    <div class="col grow"><span class="thead f15 w7">{h["previews"]}</span><span class="tsec f11">live previews</span></div>
    <div class="col grow"><span class="tbad f15 w7">{h["failed"]} failed</span><span class="tsec f11">audio was empty</span></div>
  </div>
</div>"""

    engine = f"""
<div class="tile" style="grid-column:span 3;gap:8px">
  <h2 class="title">Engine</h2>
  <div class="row g8">{live_dot(SUCCESS, 9)}<span class="thead f17 w6 ell">{h["engine"]}</span></div>
  <div class="row g6" style="flex-wrap:wrap">
    <span class="chip">{icon("cpu", 14, SEC)}{h["device"]} · {h["compute"]}</span>
    <span class="chip">{icon("activity", 14, SEC)}Live preview</span>
  </div>
  <div class="col g6 mta">
    <span class="tsec f12 w6">Serve</span>
    <button class="select"><span class="ell">{h["engine"]}</span>{icon("down", 14, SEC)}</button>
    <span class="tsec f12">Also ready: {h["other_model"]}. Paired computers can switch themselves.</span>
  </div>
</div>"""

    activity = f"""
<div class="tile" style="grid-column:span 5;gap:6px;padding:14px 10px 10px 10px">
  <div class="row jsb" style="padding:0 6px"><h2 class="title">Recent activity</h2><span class="row g6 tsec f12">{live_dot(SUCCESS, 7)}live</span></div>
  {feed([_event_row(e) for e in EVENTS], 30, 6)}
</div>"""

    everyone = CLIENTS + OFFLINE
    paired = f"""
<div class="tile" style="grid-column:span 4;gap:4px">
  <div class="row g8"><h2 class="title">Paired computers</h2><span class="badge">4</span>
    <button class="btnp mla" style="height:30px">{icon("plus", 14)}Pair a computer</button></div>
  <div class="col">{"".join(_paired_row(c, i < 3, i == 3) for i, c in enumerate(everyone))}</div>
</div>"""

    side = f"""
<div class="col g8" style="grid-column:span 3;min-height:0">
  <div class="mini">
    <div class="row g8">{dot(SUCCESS, 8)}<span class="thead f13 w6">MCP running</span>
      <button class="btnq mla" aria-label="Copy agent install prompt">{icon("copy", 14)}Copy prompt</button></div>
    <span class="tsec f11 mono ell">{h["mcp"]}</span>
  </div>
  <div class="mini">
    <div class="row jsb"><span class="thead f13 w6">Records kept here</span><span class="tsec f12">{h["stored"]} of {h["quota"]}</span></div>
    <div style="height:6px;border-radius:3px;background:{HOVER};overflow:hidden"><div style="width:6%;height:100%;border-radius:3px;background:{PURPLE}"></div></div>
  </div>
  <div class="mini">
    <div class="row jsb"><span class="thead f13 w6">Last 7 days</span><button class="btnq">Full host stats{icon("right", 13)}</button></div>
    <span class="tsec f12 ell">{h["week_requests"]} requests · {h["week_words"]} words · {h["week_audio"]}</span>
  </div>
</div>"""

    grid = (f'<div style="display:grid;grid-template-columns:repeat(12,minmax(0,1fr));grid-template-rows:164px 292px minmax(0,1fr);'
            f'gap:12px;height:100%;box-sizing:border-box;padding:16px">'
            f'{status}{now}{speed}{clients}{session}{engine}{activity}{paired}{side}</div>')
    return window(grid)
