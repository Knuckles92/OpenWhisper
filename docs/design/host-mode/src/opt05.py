"""05 · Swimlanes: the session as a timeline, one lane per computer, with what is happening now at the right edge."""
import random

from lib import (
    ACCENT,
    avatar,
    beacon,
    BORDER,
    CLIENTS,
    CYAN,
    DANGER,
    dot,
    eq,
    event_row,
    EVENTS,
    feed,
    HOST,
    icon,
    live_dot,
    odometer,
    OFFLINE,
    PURPLE,
    PURPLE_TEXT,
    SEC,
    SESSION_BARS,
    SUCCESS,
    SURFACE,
    WARNING,
    window,
)

CSS = """
.lane{display:flex;align-items:center;height:46px;border-top:1px solid #3a3a3c;box-sizing:border-box}
.lbl{width:196px;flex-shrink:0;display:flex;align-items:center;gap:10px;padding-right:12px;box-sizing:border-box;min-width:0}
.track{position:relative;flex:1 1 0;height:100%;min-width:0}
.kpi{display:flex;flex-direction:column;gap:1px;padding:0 16px;border-left:1px solid #3a3a3c}
.kpiv{font-size:20px;font-weight:700;color:#ffffff;line-height:1.1}
.mini{background:#232326;border:1px solid #2c2c2e;border-radius:10px;box-sizing:border-box;padding:0 12px;height:40px;display:flex;align-items:center;gap:10px}
"""

T0, T1, NOW = 0, 200, 195          # minutes after 1:15 PM
TRACK_W = 908
PX = TRACK_W / (T1 - T0)


def _x(minute: float) -> float:
    return (minute - T0) * PX


def _span(a: float, b: float, color: str, live: bool = False) -> str:
    edge = f"border-right:2px solid {color};" if live else ""
    return (f'<div aria-hidden="true" style="position:absolute;left:{_x(a):.1f}px;width:{_x(b) - _x(a):.1f}px;top:11px;height:24px;'
            f'border-radius:6px;background:{color};opacity:.16"></div>'
            f'<div aria-hidden="true" style="position:absolute;left:{_x(a):.1f}px;width:{_x(b) - _x(a):.1f}px;top:11px;height:24px;'
            f'border-radius:6px;border:1px solid {color};box-sizing:border-box;opacity:.55;{edge}"></div>')


def _ticks(seed: int, spans, color: str = SUCCESS) -> str:
    rng = random.Random(seed)
    out = []
    for a, b, count in spans:
        for _ in range(count):
            m = rng.uniform(a + 0.6, b - 0.4)
            out.append(f'<span style="position:absolute;left:{_x(m):.1f}px;top:16px;width:1.5px;height:14px;border-radius:1px;background:{color};opacity:.85"></span>')
    return f'<div aria-hidden="true">{"".join(out)}</div>'


def _marker(minute: float, color: str, label: str) -> str:
    return (f'<span title="{label}" style="position:absolute;left:{_x(minute) - 5:.1f}px;top:18px;width:10px;height:10px;'
            f'background:{color};transform:rotate(45deg);border-radius:2px;border:1.5px solid {SURFACE};box-sizing:border-box"></span>')


def _label(c: dict, online: bool, busy: bool, sub: str) -> str:
    tone = "tcyan w6" if busy else "tsec"
    return (f'<div class="lbl">{avatar(c, 30, busy, online)}<div class="col" style="min-width:0">'
            f'<span class="{"thead" if online else "tsec"} f13 w6 ell">{c["name"]}</span>'
            f'<span class="{tone} f11 ell">{sub}</span></div></div>')


def render() -> str:
    h = HOST
    dana, desk, travel = CLIENTS
    kitchen = OFFLINE[0]

    top = f"""
<div class="row" style="height:56px;flex-shrink:0">
  <div class="row g14">{beacon(46)}
    <div class="col g2"><h1 class="h1" style="font-size:18px">Sharing {h["engine"]}</h1>
      <span class="tsec f12">{h["name"]} · {h["lan"]} · Tailscale {h["ts"]}</span></div></div>
  <span class="grow"></span>
  <div class="kpi"><span class="kpiv">3 <span class="tsec f13 w5">of 4</span></span><span class="tsec f11">connected</span></div>
  <div class="kpi"><span class="kpiv">{odometer("14")}</span><span class="tsec f11">transcriptions</span></div>
  <div class="kpi"><span class="kpiv">{h["audio"]}</span><span class="tsec f11">of audio</span></div>
  <div class="kpi"><span class="kpiv">{h["speed"]}</span><span class="tsec f11">real time</span></div>
  <div class="kpi" style="padding-right:20px"><span class="kpiv tbad">1</span><span class="tsec f11">failed</span></div>
  <button class="btn">{icon("power", 15)}Stop sharing</button>
</div>"""

    axis = "".join(
        f'<span class="tsec f11" style="position:absolute;left:{_x(m) - 30:.1f}px;width:60px;text-align:center;top:2px">{t}</span>'
        f'<span aria-hidden="true" style="position:absolute;left:{_x(m):.1f}px;top:20px;width:1px;height:260px;background:{BORDER};opacity:.6"></span>'
        for m, t in ((15, "1:30"), (45, "2:00"), (75, "2:30"), (105, "3:00"), (135, "3:30"), (165, "4:00")))
    now_line = (f'<span aria-hidden="true" style="position:absolute;left:{_x(NOW):.1f}px;top:20px;width:1.5px;height:260px;background:{CYAN}"></span>'
                f'<span class="tcyan f11 w6" style="position:absolute;left:{_x(NOW) - 30:.1f}px;width:60px;text-align:center;top:2px">now</span>')

    # The host's own lane: requests per 15 minutes, drawn on the same time axis.
    top_bar = max(SESSION_BARS)
    host_bars = "".join(
        f'<span style="position:absolute;left:{_x(3 + i * 15) + 2:.1f}px;width:{15 * PX - 4:.1f}px;bottom:8px;'
        f'height:{v / top_bar * 34:.0f}px;border-radius:3px;background:{ACCENT};opacity:{0.9 if i == len(SESSION_BARS) - 1 else 0.5}"></span>'
        for i, v in enumerate(SESSION_BARS))
    host_lane = (f'<div class="lane" style="height:56px"><div class="lbl">{beacon(30, False)}<div class="col" style="min-width:0">'
                 f'<span class="thead f13 w6">This computer</span><span class="tsec f11">requests per 15 min</span></div></div>'
                 f'<div class="track"><div aria-hidden="true">{host_bars}</div>{_marker(167, WARNING, "Engine switched 4:02 PM")}</div></div>')

    lanes = [
        (_label(dana, True, True, "Transcribing…"),
         _span(25, 110, SUCCESS) + _span(150, NOW, CYAN, True) + _ticks(7, [(25, 110, 58), (150, NOW, 38)])
         + f'<span aria-hidden="true" style="position:absolute;left:{_x(NOW) - 5:.1f}px;top:18px;width:10px;height:10px;border-radius:50%;background:{CYAN};animation:ow-pulse 1s ease-in-out infinite"></span>'),
        (_label(desk, True, False, "Idle · last request 1 min ago"),
         _span(10, 85, SUCCESS) + _span(122, NOW, SUCCESS, True) + _ticks(11, [(10, 85, 30), (122, NOW, 21)])
         + f'<span title="Failed 4:17 PM" style="position:absolute;left:{_x(182):.1f}px;top:13px;width:2.5px;height:20px;border-radius:1px;background:{DANGER}"></span>'),
        (_label(travel, True, False, "Connected 6 min ago"),
         _marker(145, PURPLE, "Paired 3:40 PM") + _span(189, NOW, SUCCESS, True)),
        (_label(kitchen, False, False, "Seen Dec 4"),
         f'<span class="tsec f11" style="position:absolute;left:{_x(60):.0f}px;top:15px">Not connected this session</span>'),
    ]
    lane_html = "".join(f'<div class="lane">{label}<div class="track">{track}</div></div>' for label, track in lanes)

    legend = (f'<span class="row g6">{dot(SUCCESS, 7)}connected</span>'
              f'<span class="row g6"><span style="width:1.5px;height:11px;background:{SUCCESS}"></span>transcription</span>'
              f'<span class="row g6"><span style="width:2.5px;height:11px;background:{DANGER}"></span>failed</span>'
              f'<span class="row g6"><span style="width:8px;height:8px;background:{PURPLE};transform:rotate(45deg);border-radius:2px"></span>paired</span>'
              f'<span class="row g6"><span style="width:8px;height:8px;background:{WARNING};transform:rotate(45deg);border-radius:2px"></span>engine switched</span>')
    timeline = f"""
<div class="card col" style="padding:12px 16px 6px 16px;flex-shrink:0">
  <div class="row jsb" style="height:24px"><h2 class="title">Session timeline</h2>
    <div class="row g16 tsec f11">{legend}</div></div>
  <div class="rel">
    <div style="position:absolute;left:196px;top:0;width:{TRACK_W}px;height:0">{axis}{now_line}</div>
    <div style="height:22px"></div>
    {host_lane}{lane_html}
  </div>
</div>"""

    now_card = f"""
<div class="card col g8" style="width:292px;flex-shrink:0;padding:14px 16px">
  <div class="row jsb"><h2 class="title">Right now</h2><span class="tcyan f12 w6">1 request in progress</span></div>
  <div class="mini" style="border-color:rgba(100,210,255,.45);background:rgba(100,210,255,.08)">{eq(CYAN, 6, 16)}
    <span class="thead f13 w6 ell grow">Dana's MacBook Air</span><span class="tcyan f12">transcribing</span></div>
  <div class="mini">{dot(SUCCESS, 7)}<span class="tbody f13 ell grow">Front-desk PC</span><span class="tsec f12">idle 1 min</span></div>
  <div class="mini">{dot(SUCCESS, 7)}<span class="tbody f13 ell grow">Travel ThinkPad</span><span class="tsec f12">idle</span></div>
  <div class="row mta" style="border-top:1px solid {BORDER};padding-top:10px">
    <div class="col grow"><span class="thead f15 w7">{h["per_request"]}</span><span class="tsec f11">per request</span></div>
    <div class="col grow"><span class="thead f15 w7">{h["previews"]}</span><span class="tsec f11">live previews</span></div>
    <div class="col grow"><span class="thead f15 w7">{h["uptime"]}</span><span class="tsec f11">sharing</span></div>
  </div>
</div>"""

    activity = f"""
<div class="card col g4 grow" style="padding:14px 8px 8px 8px">
  <div class="row jsb" style="padding:0 8px"><h2 class="title">Recent activity</h2><span class="row g6 tsec f12">{live_dot(SUCCESS, 7)}live</span></div>
  {feed([event_row(e) for e in EVENTS], 29, 8)}
</div>"""

    side = f"""
<div class="card col g8" style="width:292px;flex-shrink:0;padding:14px 16px">
  <div class="row jsb"><h2 class="title">Engine</h2><span class="row g6 tok f12 w6">{live_dot(SUCCESS, 7)}Ready</span></div>
  <button class="select"><span class="ell">{h["engine"]}</span>{icon("down", 14, SEC)}</button>
  <span class="tsec f12">{h["device"]} · {h["compute"]} · live preview · also ready: {h["other_model"]}</span>
  <div class="hr" style="margin:2px 0"></div>
  <div class="row g8">{dot(SUCCESS, 8)}<span class="thead f13 w6">MCP running</span><span class="tsec f11 mono ell grow">127.0.0.1:8765</span></div>
  <div class="row g8">{icon("db", 15, PURPLE_TEXT)}<span class="thead f13 w6">Records</span><span class="tsec f12 grow">{h["stored"]} of {h["quota"]}</span></div>
  <div class="row g8 mta"><button class="btnp grow" style="justify-content:center">{icon("plus", 14)}Pair a computer</button>
    <button class="btn" aria-label="Full host stats">{icon("chart", 15)}</button></div>
</div>"""

    bottom = f'<div class="row g12" style="flex:1 1 0;min-height:0;align-items:stretch">{now_card}{activity}{side}</div>'
    return window(f'<div class="col g12" style="height:100%;box-sizing:border-box;padding:12px 16px 16px 16px">{top}{timeline}{bottom}</div>')
