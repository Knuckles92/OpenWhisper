"""06 · Ambient: one calm sentence you can read from across the room; everything else waits in a dock."""
from lib import (
    avatar,
    BORDER,
    CLIENTS,
    CYAN,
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
    SEC,
    SUCCESS,
    SURFACE,
    window,
)

CSS = """
.fact{display:flex;flex-direction:column;align-items:center;gap:4px;padding:0 30px}
.factv{font-size:30px;font-weight:700;color:#ffffff;line-height:1;letter-spacing:-.02em}
.who{display:flex;align-items:center;gap:9px;width:162px;min-width:0;flex-shrink:0}
"""

RX, RY = 590, 250


def _halo(radius: int, delay: float, alpha: float) -> str:
    return (f'<div aria-hidden="true" style="position:absolute;left:{RX - radius}px;top:{RY - radius}px;width:{radius * 2}px;height:{radius * 2}px;'
            f'border-radius:50%;border:1px solid rgba(48,209,88,{alpha});box-sizing:border-box;'
            f'animation:ow-breathe 6s ease-in-out {-delay}s infinite"></div>')


def _who(c: dict, online: bool) -> str:
    busy = bool(c.get("busy"))
    sub = "Transcribing…" if busy else (c["state"] if not online else f'Idle · {c["conn"]}')
    return (f'<div class="who">{avatar(c, 30, busy, online)}<div class="col" style="min-width:0">'
            f'<span class="{"thead" if online else "tsec"} f12 w6 ell">{c["name"]}</span>'
            f'<span class="{"tcyan w6" if busy else "tsec"} f11 ell">{sub}</span></div></div>')


def render() -> str:
    h = HOST
    halos = _halo(170, 0, .30) + _halo(270, 1.2, .20) + _halo(390, 2.4, .13) + _halo(530, 3.6, .08)

    top = f"""
<div class="row jsb tsec f12" style="position:absolute;left:24px;right:24px;top:18px">
  <span class="row g8">{icon("wifi", 14, SUCCESS)}{h["name"]} · {h["lan"]}<span>·</span>{icon("globe", 14, SUCCESS)}Tailscale {h["ts"]}</span>
  <span class="row g16"><span class="row g6">{dot(SUCCESS, 7)}MCP running</span><span>up {h["uptime"]} · since {h["since"]}</span></span>
</div>"""

    facts = f"""
<div class="row" style="margin-top:34px">
  <div class="fact"><span class="factv">{odometer("14")}</span><span class="tsec f12">transcriptions</span></div>
  <div class="vr" style="height:40px;align-self:center"></div>
  <div class="fact"><span class="factv">{h["audio"]}</span><span class="tsec f12">of audio</span></div>
  <div class="vr" style="height:40px;align-self:center"></div>
  <div class="fact"><span class="factv">{h["speed"]}</span><span class="tsec f12">faster than real time</span></div>
  <div class="vr" style="height:40px;align-self:center"></div>
  <div class="fact"><span class="factv">{h["per_request"]}</span><span class="tsec f12">per request</span></div>
  <div class="vr" style="height:40px;align-self:center"></div>
  <div class="fact"><span class="factv tbad">1</span><span class="tsec f12">failed</span></div>
</div>"""

    centre = f"""
<div class="col ac" style="position:absolute;left:0;right:0;top:132px">
  <span class="row g8 tok f12 w7" style="letter-spacing:.12em">{live_dot(SUCCESS, 8)}SHARING</span>
  <h1 style="margin:14px 0 0 0;font-size:52px;font-weight:700;line-height:1.08;letter-spacing:-.025em;color:#ffffff;text-align:center">{h["engine"]}</h1>
  <span style="font-size:52px;font-weight:700;line-height:1.08;letter-spacing:-.025em;color:{SEC};text-align:center">with 3 of your computers</span>
  <div class="row g10" style="margin-top:26px;background:rgba(100,210,255,.10);border:1px solid rgba(100,210,255,.40);border-radius:22px;padding:9px 18px">
    {eq(CYAN, 7, 18)}<span class="tcyan f15 w6">Transcribing for Dana's MacBook Air right now</span>
  </div>
  {facts}
</div>"""

    ticker = f"""
<div class="row" style="position:absolute;left:290px;right:290px;bottom:112px;background:{SURFACE};border:1px solid {BORDER};border-radius:10px;padding:0 6px;height:34px;overflow:hidden">
  <div class="grow">{feed([event_row(e) for e in EVENTS], 34, 1)}</div>
</div>"""

    dock = f"""
<div class="row g12" style="position:absolute;left:20px;right:20px;bottom:20px;height:72px;background:{SURFACE};border:1px solid {BORDER};border-radius:16px;padding:0 16px;box-sizing:border-box">
  {"".join(_who(c, True) for c in CLIENTS)}{_who(OFFLINE[0], False)}
  <span class="grow"></span>
  <button class="btn" aria-label="Switch model" style="padding:0 10px">{icon("cpu", 16)}</button>
  <button class="btnp">{icon("plus", 14)}Pair a computer</button>
  <button class="btn">{icon("power", 15)}Stop sharing</button>
</div>"""
    return window(f'<div class="rel" style="height:100%">{halos}{top}{centre}{ticker}{dock}</div>')
