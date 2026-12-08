"""02 · Constellation: the host at the centre, paired computers in orbit by the network they come in on."""
import math

from lib import (
    avatar,
    beacon,
    BG,
    BORDER,
    BORDER_SUB,
    CLIENTS,
    CYAN,
    dot,
    eq,
    event_row,
    EVENTS,
    FAINT,
    feed,
    HOST,
    icon,
    link_line,
    live_dot,
    odometer,
    OFFLINE,
    SEC,
    SUCCESS,
    SURFACE,
    traveller,
    window,
)

CSS = """
.stat{background:#232326;border:1px solid #2c2c2e;border-radius:10px;box-sizing:border-box;padding:10px 12px;display:flex;flex-direction:column;gap:2px;min-width:0}
.statv{font-size:24px;font-weight:700;color:#ffffff;line-height:1.1;letter-spacing:-.01em}
.tag{position:absolute;font-size:10px;font-weight:600;letter-spacing:.09em;text-transform:uppercase;color:#98989d;background:#1c1c1e;padding:0 6px}
.label{position:absolute;background:#2c2c2e;border:1px solid #3a3a3c;border-radius:10px;box-sizing:border-box;padding:7px 11px;display:flex;flex-direction:column;gap:1px;white-space:nowrap}
"""

CX, CY = 388, 392
R_LAN, R_TS = 132, 240


def _at(radius: float, degrees: float) -> tuple[float, float]:
    return CX + radius * math.cos(math.radians(degrees)), CY + radius * math.sin(math.radians(degrees))


def _orbit(radius: int, color: str, dashed: bool = False) -> str:
    style = "dashed" if dashed else "solid"
    return (f'<div aria-hidden="true" style="position:absolute;left:{CX - radius}px;top:{CY - radius}px;width:{radius * 2}px;'
            f'height:{radius * 2}px;border-radius:50%;border:1px {style} {color};box-sizing:border-box"></div>')


def _node(x: float, y: float, client: dict, online: bool, side: str) -> str:
    busy = bool(client.get("busy"))
    if busy:
        state = f'<span class="row g6 tcyan f12 w6">{eq(CYAN, 5, 12)}Transcribing…</span>'
    elif online:
        state = f'<span class="tsec f12">{client["state"]}</span>'
    else:
        state = f'<span class="tsec f12">Not connected · {client["state"].replace("Seen", "seen")}</span>'
    size = 44
    pos = {"right": f"left:{x + 32:.0f}px;top:{y - 24:.0f}px",
           "left": f"right:{760 - x + 32:.0f}px;top:{y - 24:.0f}px;align-items:flex-end",
           "below": f"left:{x - 84:.0f}px;top:{y + 32:.0f}px;width:168px;align-items:center"}[side]
    name_color = "thead" if online else "tsec"
    return (f'<span style="position:absolute;left:{x - size / 2:.0f}px;top:{y - size / 2:.0f}px">{avatar(client, size, busy, online)}</span>'
            f'<div class="label" style="{pos}"><span class="{name_color} f13 w6">{client["name"]}</span>{state}</div>')


def render() -> str:
    h = HOST
    dana, desk, travel = CLIENTS
    kitchen = OFFLINE[0]
    p_dana = _at(R_TS, -58)
    p_travel = _at(R_TS, 152)
    p_desk = _at(R_LAN, -152)
    p_kitchen = _at(R_LAN, 34)

    links = (link_line(CX, CY, *p_dana, "rgba(100,210,255,.55)", 1.5)
             + link_line(CX, CY, *p_desk, "rgba(48,209,88,.5)", 1.5)
             + link_line(CX, CY, *p_travel, "rgba(48,209,88,.5)", 1.5)
             + link_line(CX, CY, *p_kitchen, FAINT, 1.5, True))
    # Audio comes in along the busy link; text goes back.
    pulses = "".join(traveller(*p_dana, CX, CY, CYAN, 6, 1.5, i * 0.5) for i in range(3))
    pulses += traveller(CX, CY, *p_dana, SUCCESS, 5, 3.0, 1.0)

    stage = f"""
<div class="rel" style="width:760px;height:100%;flex-shrink:0;overflow:hidden">
  {_orbit(330, BORDER_SUB, True)}{_orbit(R_TS, BORDER)}{_orbit(R_LAN, BORDER)}
  <span class="tag" style="left:{CX - 28}px;top:{CY - R_LAN - 7}px">Your network</span>
  <span class="tag" style="left:{CX - 26}px;top:{CY - R_TS - 7}px">Tailscale</span>
  {links}{pulses}
  <span style="position:absolute;left:{CX - 48}px;top:{CY - 48}px">{beacon(96)}</span>
  <div class="col ac g2" style="position:absolute;left:{CX - 90}px;top:{CY + 50}px;width:180px;text-align:center">
    <span class="thead f13 w6" style="background:{BG};padding:0 6px">{h["name"]}</span>
  </div>
  {_node(*p_dana, dana, True, "right")}{_node(*p_desk, desk, True, "left")}
  {_node(*p_travel, travel, True, "below")}{_node(*p_kitchen, kitchen, False, "right")}
  <div class="col g4" style="position:absolute;left:20px;top:18px">
    <h1 class="h1" style="font-size:22px">Sharing {h["engine"]}</h1>
    <span class="tbody f13">3 of 4 paired computers connected · up {h["uptime"]}</span>
  </div>
  <button class="btn" style="position:absolute;right:20px;top:18px">{icon("power", 15)}Stop sharing</button>
  <div class="row g8" style="position:absolute;left:20px;bottom:18px">
    <span class="chip">{icon("wifi", 14, SUCCESS)}<span class="tsec">LAN</span>{h["lan"]}</span>
    <span class="chip">{icon("globe", 14, SUCCESS)}<span class="tsec">Tailscale</span>{h["ts"]}</span>
    <span class="chip">{icon("shield", 14, SEC)}<span class="mono f11">{h["ident"]}</span></span>
  </div>
  <div class="row g12 tsec f11" style="position:absolute;right:20px;bottom:24px">
    <span class="row g6">{dot(CYAN, 6)}audio in</span><span class="row g6">{dot(SUCCESS, 6)}text back</span>
  </div>
</div>"""

    side = f"""
<div class="col g12 grow" style="border-left:1px solid {BORDER};background:{SURFACE};padding:16px;box-sizing:border-box;min-width:0">
  <div class="col g8">
    <div class="row jsb"><h2 class="title">Engine</h2><span class="row g6 tok f12 w6">{live_dot(SUCCESS, 7)}Ready</span></div>
    <span class="thead f17 w6">{h["engine"]}</span>
    <div class="row g6"><span class="chip">{icon("cpu", 14, SEC)}{h["device"]} · {h["compute"]}</span>
      <span class="chip">{icon("activity", 14, SEC)}Live preview</span></div>
    <button class="select"><span class="row g8"><span class="tsec">Serve</span>{h["engine"]}</span>{icon("down", 14, SEC)}</button>
  </div>
  <div class="hr"></div>
  <div class="col g8">
    <div class="row jsb"><h2 class="title">This session</h2><span class="tsec f12">since {h["since"]}</span></div>
    <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px">
      <div class="stat"><span class="statv">{odometer("14")}</span><span class="tsec f12">transcriptions · <span class="tbad">1 failed</span></span></div>
      <div class="stat"><span class="statv">{h["audio"]}</span><span class="tsec f12">of audio</span></div>
      <div class="stat"><span class="statv">{h["speed"]}</span><span class="tsec f12">faster than real time</span></div>
      <div class="stat"><span class="statv">{h["per_request"]}</span><span class="tsec f12">per request</span></div>
    </div>
  </div>
  <div class="hr"></div>
  <div class="col g6 grow" style="min-height:0">
    <h2 class="title">Recent activity</h2>
    <div style="margin:0 -8px">{feed([event_row(e, 54) for e in EVENTS], 29, 8)}</div>
  </div>
  <div class="row g8">
    <span class="row g8 grow sunk" style="height:34px;padding:0 10px">{dot(SUCCESS, 8)}<span class="thead f12 w6">MCP</span>
      <span class="tsec f11 mono ell">127.0.0.1:8765</span></span>
    <button class="btnp">{icon("plus", 14)}Pair a computer</button>
  </div>
</div>"""
    return window(f'<div class="row" style="height:100%;align-items:stretch">{stage}{side}</div>')
