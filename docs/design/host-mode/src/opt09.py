"""09 · Rack: the host as a rack of labelled units, each with its own lights, growing out of the page's server glyph."""
from lib import (
    ACCENT,
    ACCENT_SOFT,
    ACTIVE,
    BG,
    BODY,
    BORDER_STRONG,
    CLIENTS,
    CYAN,
    DANGER,
    EVENT_TONE,
    EVENTS,
    FAINT,
    feed,
    HEAD,
    HOST,
    HOVER,
    icon,
    kind_icon,
    MUTED,
    odometer,
    OFFLINE,
    PURPLE,
    SOFT,
    SUCCESS,
    SUNKEN,
    TEXT,
    WARNING,
    window,
)

CSS = """
.unit{display:flex;align-items:stretch;background:#2c2c2e;border:1px solid #48484a;border-radius:7px;box-sizing:border-box;min-height:0}
.ear{width:18px;flex-shrink:0;display:flex;flex-direction:column;justify-content:space-between;align-items:center;padding:8px 0;box-sizing:border-box;background:#232326}
.ulabel{width:112px;flex-shrink:0;display:flex;flex-direction:column;justify-content:center;gap:2px;padding:0 12px;box-sizing:border-box;border-right:1px solid #3a3a3c}
.ubody{flex:1 1 0;min-width:0;display:flex;align-items:center;gap:12px;padding:0 14px;box-sizing:border-box}
.lcd{background:#141416;border:1px solid #3a3a3c;border-radius:6px;box-sizing:border-box;padding:0 12px;display:flex;align-items:center;gap:10px;min-width:0}
.plate{font-size:10px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:#98989d}
.slot{flex:1 1 0;min-width:0;display:flex;flex-direction:column;align-items:center;gap:6px}
.jack{width:74px;height:50px;border-radius:7px;background:#141416;border:1px solid #48484a;box-sizing:border-box;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px}
.digits{font-family:'JetBrains Mono', ui-monospace, Menlo, Consolas, monospace;font-size:26px;font-weight:700;color:#ffffff;line-height:1}
.push{font-family:inherit;font-size:12px;font-weight:600;height:32px;border-radius:7px;padding:0 12px;display:inline-flex;align-items:center;gap:8px;cursor:pointer;white-space:nowrap;box-sizing:border-box}
"""


def led(color: str, on: bool = True, blink: float = 0.0, size: int = 8) -> str:
    glow = f"box-shadow:0 0 7px {color};" if on else ""
    anim = f"animation:ow-pulse {blink}s steps(2, jump-none) infinite;" if blink else ""
    return (f'<span aria-hidden="true" style="width:{size}px;height:{size}px;border-radius:50%;flex-shrink:0;display:inline-block;'
            f'background:{color if on else FAINT};{glow}{anim}"></span>')


def _screw() -> str:
    return f'<span aria-hidden="true" style="width:6px;height:6px;border-radius:50%;background:{BG};border:1px solid {ACTIVE};box-sizing:border-box"></span>'


def unit(number: str, name: str, body: str, height: int, grow: bool = False) -> str:
    size = "flex:1 1 0" if grow else f"height:{height}px;flex-shrink:0"
    ear = f'<div class="ear" style="border-radius:6px 0 0 6px">{_screw()}{_screw()}</div>'
    ear_r = f'<div class="ear" style="border-radius:0 6px 6px 0">{_screw()}{_screw()}</div>'
    return (f'<div class="unit" style="{size}">{ear}<div class="ulabel"><span class="mono tsec f10">{number}</span>'
            f'<h2 class="plate" style="margin:0;color:{SOFT}">{name}</h2></div><div class="ubody">{body}</div>{ear_r}</div>')


def _port(label: str, value: str, color: str = SUCCESS) -> str:
    return (f'<div class="lcd" style="height:44px;flex:1 1 0">{led(color)}<div class="col" style="min-width:0">'
            f'<span class="plate">{label}</span><span class="mono thead f12 ell">{value}</span></div></div>')


def _slot(c: dict | None, online: bool = False, index: int = 0) -> str:
    if c is None:
        if index == 4:
            return (f'<div class="slot"><button class="jack" style="border-style:dashed;border-color:{ACCENT};color:{ACCENT_SOFT};cursor:pointer;font-family:inherit">'
                    f'{icon("plus", 18, ACCENT_SOFT)}</button><span class="tlink f12 w6">Pair a computer</span><span class="tsec f11">port {index + 1}</span></div>')
        return (f'<div class="slot"><div class="jack" style="opacity:.5">{led(FAINT, False)}</div>'
                f'<span class="tsec f12">Free</span><span class="tsec f11">port {index + 1}</span></div>')
    busy = bool(c.get("busy"))
    link = led(SUCCESS, online)
    act = led(CYAN, busy, 0.35) if busy else led(SUCCESS, False)
    edge = f"border-color:{CYAN}" if busy else ""
    sub = "Transcribing…" if busy else (f'Idle · {c["conn"]}' if online else c["state"])
    return (f'<div class="slot"><div class="jack" style="{edge}"><span class="row g8">{link}{act}</span>'
            f'{kind_icon(c, 18, HEAD if online else MUTED)}</div>'
            f'<span class="{"thead" if online else "tsec"} f11 w6 ell" style="max-width:100%">{c["name"]}</span>'
            f'<span class="{"tcyan w6" if busy else "tsec"} f11 ell">{sub}</span></div>')


def _counter(value: str, caption: str, tone: str = "") -> str:
    return (f'<div class="lcd" style="height:60px;flex:1 1 0;flex-direction:column;align-items:flex-start;justify-content:center;gap:5px">'
            f'<span class="digits {tone}">{value}</span><span class="plate">{caption}</span></div>')


def _log(e) -> str:
    when, kind, name, what = e
    return (f'<span class="tsec f11 mono noshrink" style="width:62px;padding-left:8px">{when}</span>{led(EVENT_TONE[kind], True, 0, 6)}'
            f'<span class="mono f12 ell" style="color:{BODY};padding-left:10px"><span class="thead w7">{name}</span> {what}</span>')


def render() -> str:
    h = HOST
    status = (f'{led(SUCCESS, True, 1.6, 12)}<h1 style="margin:0;font-size:13px;font-weight:700;letter-spacing:.1em;color:{SUCCESS}">SHARING</h1>'
              f'<div class="lcd grow" style="height:38px"><span class="thead f15 w7 ell">{h["engine"]}</span>'
              f'<span class="tsec f12">serving 3 of 4 paired computers</span><span class="grow"></span>'
              f'<span class="plate">up</span><span class="mono thead f13 w7">{h["uptime"]}</span></div>'
              f'<button class="push" style="background:{HOVER};border:1px solid {BORDER_STRONG};color:{TEXT}">{icon("power", 15)}Stop sharing</button>')

    network = (_port("LAN", h["lan"]) + _port("Tailscale", h["ts"]) + _port("MCP · agents", "127.0.0.1:8765/mcp")
               + _port("Identity", h["ident"], ACCENT))

    vu = "".join(
        f'<span style="width:5px;height:26px;border-radius:2px;background:{CYAN if i < 20 else (WARNING if i < 25 else DANGER)};transform-origin:bottom;'
        f'animation:ow-eq {0.8 + (i % 4) * 0.13:.2f}s ease-in-out {-(i * 0.09) % 0.9:.2f}s infinite;opacity:{1 if i < 20 else .8}"></span>'
        for i in range(28))
    engine = (f'<div class="lcd col" style="height:92px;flex:1 1 0;align-items:flex-start;justify-content:center;gap:6px">'
              f'<span class="row g10">{led(SUCCESS)}<span class="thead w7" style="font-size:22px;letter-spacing:-.01em">{h["engine"]}</span></span>'
              f'<span class="tsec f12">{h["device"]} · {h["compute"]} · live preview supported · ready</span></div>'
              f'<div class="lcd col" style="height:92px;width:262px;flex-shrink:0;align-items:flex-start;justify-content:center;gap:8px">'
              f'<span class="row jsb" style="width:100%"><span class="plate">Audio in</span><span class="tcyan f11 w6">Dana\'s MacBook Air</span></span>'
              f'<span aria-hidden="true" class="row" style="gap:3px;height:26px;align-items:flex-end">{vu}</span></div>'
              f'<div class="col g6 noshrink"><span class="plate">Serve</span>'
              f'<button class="push" aria-pressed="true" style="background:rgba(48,209,88,.14);border:1px solid rgba(48,209,88,.55);color:{HEAD}">{led(SUCCESS)}{h["engine"]}</button>'
              f'<button class="push" style="background:{SUNKEN};border:1px solid {BORDER_STRONG};color:{BODY}">{led(FAINT, False)}{h["other_model"]}</button></div>')

    ports = ("".join(_slot(c, True, i) for i, c in enumerate(CLIENTS)) + _slot(OFFLINE[0], False, 3)
             + "".join(_slot(None, False, i) for i in range(4, 8)))

    counters = (_counter(odometer("14"), "transcriptions") + _counter(h["audio"], "audio") + _counter(h["speed"], "real time")
                + _counter(h["per_request"], "per request") + _counter("1", "failed", "tbad") + _counter(h["week_requests"], "requests · 7 days"))

    seg = "".join(f'<span style="flex:1 1 0;height:14px;border-radius:2px;background:{PURPLE if i < 1 else HOVER}"></span>' for i in range(20))
    log = (f'<div class="lcd grow" style="height:calc(100% - 24px);padding:0 4px;align-items:stretch"><div class="grow" style="align-self:center">{feed([_log(e) for e in EVENTS], 26, 5)}</div></div>'
           f'<div class="col g8 noshrink" style="width:236px"><span class="row jsb"><span class="plate">Records kept</span>'
           f'<span class="mono thead f12">{h["stored"]} / {h["quota"]}</span></span>'
           f'<span aria-hidden="true" class="row" style="gap:3px">{seg}</span>'
           f'<span class="row jsb"><span class="tsec f11">{h["free"]} free on disk</span><button class="btnq">Full stats{icon("right", 13)}</button></span></div>')

    rack = (unit("U1", "Status", status, 62) + unit("U2", "Network", network, 68) + unit("U3", "Engine", engine, 116)
            + unit("U4", "Computers", ports, 136) + unit("U5", "Session", counters, 84) + unit("U6", "Log · storage", log, 0, True))
    return window(f'<div class="col g8" style="height:100%;box-sizing:border-box;padding:14px 16px;background:#161618">{rack}</div>')
