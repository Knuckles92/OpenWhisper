"""10 · Daylight ledger: the light theme. A table of computers, a week of activity, and pairing in progress."""
import random

from lib import (
    bars,
    CLIENTS,
    dot,
    eq,
    EVENTS,
    feed,
    HOST,
    icon,
    kind_icon,
    live_dot,
    odometer,
    OFFLINE,
    spark,
    window,
)

L_BG, L_SURF, L_SUNK, L_HOVER = "#f2f2f7", "#ffffff", "#f7f7f9", "#e9e9ee"
L_BORDER, L_BSUB, L_BSTRONG = "#d9d9de", "#e5e5ea", "#c7c7cc"
L_TEXT, L_HEAD, L_BODY, L_SEC = "#1d1d1f", "#111113", "#3a3a3c", "#636368"
L_ACCENT, L_LINK = "#007aff", "#0066cc"
L_OK, L_OK_TEXT = "#34c759", "#197a35"
L_CYAN, L_CYAN_TEXT = "#0b7fcf", "#0a6cb0"
L_BAD, L_WARN, L_PURPLE = "#d70015", "#b25e00", "#8e3fc4"

CSS = f"""
.lcard{{background:{L_SURF};border:1px solid {L_BORDER};border-radius:14px;box-sizing:border-box;overflow:hidden}}
.lh{{color:{L_HEAD}}} .lb{{color:{L_BODY}}} .ls{{color:{L_SEC}}} .lok{{color:{L_OK_TEXT}}} .lcy{{color:{L_CYAN_TEXT}}} .lbad{{color:{L_BAD}}} .llink{{color:{L_LINK}}}
.ltitle{{font-size:14px;font-weight:700;color:{L_HEAD};margin:0}}
.lcap{{font-size:11px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:{L_SEC}}}
.num{{font-size:34px;font-weight:700;color:{L_HEAD};line-height:1;letter-spacing:-.025em}}
.numc{{display:flex;flex-direction:column;gap:6px;flex:1 1 0;padding:0 18px;border-left:1px solid {L_BORDER}}}
.trow{{display:grid;grid-template-columns:minmax(0,1.5fr) 128px 104px minmax(0,1.15fr) 84px;align-items:center;gap:12px;padding:0 16px;box-sizing:border-box}}
.pill{{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:600;border-radius:11px;padding:2px 9px;white-space:nowrap}}
.lbtn{{font-family:inherit;font-size:13px;font-weight:600;color:{L_TEXT};background:{L_SURF};border:1px solid {L_BSTRONG};border-radius:9px;padding:0 14px;height:34px;display:inline-flex;align-items:center;gap:7px;cursor:pointer;white-space:nowrap}}
.lq{{font-family:inherit;font-size:12px;font-weight:600;color:{L_LINK};background:transparent;border:none;padding:0;display:inline-flex;align-items:center;gap:5px;cursor:pointer;white-space:nowrap}}
.lsel{{font-family:inherit;font-size:13px;color:{L_TEXT};background:{L_SUNK};border:1px solid {L_BSTRONG};border-radius:8px;padding:0 10px;height:32px;display:flex;align-items:center;justify-content:space-between;gap:8px;cursor:pointer;box-sizing:border-box;width:100%}}
.lchip{{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:{L_BODY};background:{L_SURF};border:1px solid {L_BORDER};border-radius:8px;padding:4px 9px;white-space:nowrap}}
"""

TONE = {"ok": L_OK, "fail": "#ff3b30", "conn": L_ACCENT, "pair": "#af52de", "switch": "#ff9500", "disc": "#aeaeb2"}


def _row(c: dict, online: bool) -> str:
    busy = bool(c.get("busy"))
    if busy:
        status = (f'<span class="pill lcy" style="background:rgba(11,127,207,.10);border:1px solid rgba(11,127,207,.35)">'
                  f'{eq(L_CYAN, 4, 11, 2, 2)}Transcribing…</span>')
    elif online:
        status = f'<span class="pill lok" style="background:rgba(52,199,89,.12);border:1px solid rgba(52,199,89,.45)">{dot(L_OK, 6)}Connected</span>'
    else:
        status = f'<span class="pill ls" style="background:{L_SUNK};border:1px solid {L_BORDER}">{c["state"]}</span>'
    name = "lh" if online else "ls"
    session = (f'<span class="lb f13"><span class="lh w6">{c["n"]}</span> · {c["audio"]}</span>' if online and c.get("n")
               else f'<span class="ls f13">{"Nothing yet" if online else "—"}</span>')
    kept = f'<span class="lb f12 ell">{c["stored"]}</span>' if c.get("stored") else '<span class="ls f12">Nothing kept</span>'
    net = f'{c["via"]} · {c["addr"]}' if online else f'Paired {c["paired"]}'
    chart = spark(c["trend"], 84, 22, L_CYAN if busy else "#8e8e93") if online and c.get("n") else ""
    glyph = (f'<span aria-hidden="true" style="width:30px;height:30px;border-radius:50%;background:{L_SUNK};border:1px solid {L_BORDER};'
             f'display:inline-flex;align-items:center;justify-content:center;flex-shrink:0">{kind_icon(c, 15, L_HEAD if online else "#8e8e93")}</span>')
    return (f'<div class="trow" style="height:48px;border-top:1px solid {L_BSUB}">'
            f'<span class="row g10" style="min-width:0">{glyph}<span class="col" style="min-width:0"><span class="{name} f13 w6 ell">{c["name"]}</span>'
            f'<span class="ls f11 ell">{net}</span></span></span><span>{status}</span>{session}{kept}{chart}</div>')


def _heat() -> str:
    rng = random.Random(4)
    cells = []
    for day in range(7):
        for hour in range(24):
            base = 0.0
            workday = day not in (4, 5)  # rows run Tue … Mon; Sat and Sun are quiet
            if 8 <= hour <= 18:
                base = 0.75 if workday else 0.18
            elif 19 <= hour <= 21:
                base = 0.3 if workday else 0.1
            level = max(0.0, min(1.0, base + rng.uniform(-0.3, 0.3))) if base else (0.0 if rng.random() < 0.9 else 0.2)
            if day == 6 and hour > 16:
                level = 0.0  # today, later than now
            color = L_HOVER if level < 0.08 else f"rgba(0,122,255,{0.18 + level * 0.82:.2f})"
            cells.append(f'<span style="background:{color};border-radius:3px"></span>')
    grid = ('<div aria-hidden="true" style="display:grid;grid-template-columns:repeat(24,13px);grid-auto-rows:13px;gap:3px">'
            + "".join(cells) + "</div>")
    days = "".join(f'<span class="ls f11" style="height:13px;line-height:13px">{d}</span>' for d in ("Tue", "Wed", "Thu", "Fri", "Sat", "Sun", "Mon"))
    hours = "".join(f'<span class="ls f11" style="width:96px">{t}</span>' for t in ("12 AM", "6 AM", "12 PM", "6 PM"))
    return (f'<div class="row g8" style="align-items:flex-start"><div class="col" style="gap:3px;width:26px">{days}</div>'
            f'<div class="col g6">{grid}<div class="row">{hours}</div></div></div>')


def _event(e) -> str:
    when, kind, name, what = e
    sep = " · " if kind in ("ok", "fail") else " "
    return (f'<span class="ls f12 noshrink" style="width:54px;padding-left:8px">{when}</span>{dot(TONE[kind], 7, "margin-right:9px")}'
            f'<span class="lb f12 ell" style="padding-right:8px"><span class="lh w6">{name}</span>{sep}{what}</span>')


def render() -> str:
    h = HOST
    head = f"""
<div class="row g16">
  <div class="col g4 grow">
    <span class="row g8 lok f11 w7" style="letter-spacing:.1em">{live_dot(L_OK, 8)}SHARING · UP {h["uptime"].upper()}</span>
    <h1 style="margin:0;font-size:28px;font-weight:700;letter-spacing:-.02em;color:{L_HEAD};line-height:1.15">{h["engine"]} is serving 3 computers</h1>
    <div class="row g8" style="margin-top:4px">
      <span class="lchip">{icon("wifi", 14, L_OK_TEXT)}<span class="ls">LAN</span>{h["lan"]}</span>
      <span class="lchip">{icon("globe", 14, L_OK_TEXT)}<span class="ls">Tailscale</span>{h["ts"]}</span>
      <span class="lchip">{icon("shield", 14, L_SEC)}<span class="mono f11">{h["ident"]}</span></span>
    </div>
  </div>
  <button class="lbtn" style="align-self:flex-start">{icon("power", 15)}Stop sharing</button>
</div>"""

    numbers = f"""
<div class="row" style="border-top:1px solid {L_BORDER};border-bottom:1px solid {L_BORDER};padding:14px 0;margin-left:-18px">
  <div class="numc" style="border-left:none"><span class="num">{odometer("14")}</span><span class="ls f12">transcriptions</span></div>
  <div class="numc"><span class="num">{h["audio"]}</span><span class="ls f12">of audio</span></div>
  <div class="numc"><span class="num">{h["speed"]}</span><span class="ls f12">faster than real time</span></div>
  <div class="numc"><span class="num">{h["per_request"]}</span><span class="ls f12">per request</span></div>
  <div class="numc" style="flex:0 0 92px"><span class="num lbad">1</span><span class="ls f12">failed</span></div>
</div>"""

    table = f"""
<div class="lcard">
  <div class="row jsb" style="height:40px;padding:0 16px"><h2 class="ltitle">Computers</h2><span class="ls f12">3 of 4 connected</span></div>
  <div class="trow lcap" style="height:26px;background:{L_SUNK};border-top:1px solid {L_BSUB}">
    <span>Computer</span><span>Status</span><span>This session</span><span>Kept here</span><span>Last 3 h</span></div>
  {"".join(_row(c, True) for c in CLIENTS)}{_row(OFFLINE[0], False)}
</div>"""

    week_bars = bars([212, 190, 240, 178, 38, 62, 264], 238, 74, "rgba(0,122,255,.35)", 8, L_ACCENT, 3)
    week = f"""
<div class="lcard row g24 grow" style="padding:14px 16px;align-items:stretch;min-height:0">
  <div class="col g10">
    <div class="row g8"><h2 class="ltitle">This week, by hour</h2><span class="ls f12">darker is busier</span></div>
    {_heat()}
  </div>
  <div style="width:1px;background:{L_BORDER}"></div>
  <div class="col g8 grow">
    <div class="row jsb"><h2 class="ltitle">Last 7 days</h2><button class="lq">Full host stats{icon("right", 13)}</button></div>
    <span class="lb f13"><span class="lh w7">{h["week_requests"]}</span> requests · <span class="lh w7">{h["week_words"]}</span> words · {h["week_audio"]}</span>
    <div class="col g4 mta">{week_bars}
      <div class="row ls f11" style="width:238px;gap:8px"><span style="flex:1 1 0;text-align:center">Tue</span><span style="flex:1 1 0;text-align:center">Wed</span><span style="flex:1 1 0;text-align:center">Thu</span><span style="flex:1 1 0;text-align:center">Fri</span><span style="flex:1 1 0;text-align:center">Sat</span><span style="flex:1 1 0;text-align:center">Sun</span><span style="flex:1 1 0;text-align:center">Mon</span></div></div>
  </div>
</div>"""

    pairing = f"""
<div class="lcard col g8" style="padding:14px 16px;background:#e8f1fd;border-color:#9cc4f2">
  <div class="row jsb"><h2 class="ltitle">Pairing code</h2><span class="llink f12 w6">expires in 1:42</span></div>
  <span style="font-size:38px;font-weight:700;letter-spacing:.14em;color:{L_HEAD};line-height:1.1">482 913</span>
  <div style="height:4px;border-radius:2px;background:rgba(0,122,255,.2);overflow:hidden"><div style="width:57%;height:100%;background:{L_ACCENT};border-radius:2px"></div></div>
  <div class="row g12"><span class="lb f12 grow">Enter this code on the other computer, in Settings → Remote engine.</span>
    <button class="lbtn" style="height:30px">Cancel</button></div>
</div>"""

    engine = f"""
<div class="lcard col g8" style="padding:14px 16px">
  <div class="row jsb"><h2 class="ltitle">Engine</h2><span class="row g6 lok f12 w6">{dot(L_OK, 7)}Ready</span></div>
  <button class="lsel"><span class="ell">{h["engine"]}</span>{icon("down", 14, L_SEC)}</button>
  <span class="ls f12">{h["device"]} · {h["compute"]} · live preview. Also ready: {h["other_model"]}.</span>
</div>"""

    mcp = f"""
<div class="lcard col g6" style="padding:12px 16px">
  <div class="row g8">{dot(L_OK, 8)}<h2 class="ltitle">MCP running</h2><span class="grow"></span>
    <button class="lq">{icon("copy", 14)}Copy agent prompt</button></div>
  <span class="ls f11 mono ell">{h["mcp"]}</span>
  <div class="row jsb" style="margin-top:2px"><span class="ls f12">Records kept here</span><span class="lb f12">{h["stored"]} of {h["quota"]}</span></div>
</div>"""

    activity = f"""
<div class="lcard col g4 grow" style="padding:12px 8px 8px 8px;min-height:0">
  <div class="row jsb" style="padding:0 8px"><h2 class="ltitle">Recent activity</h2><span class="row g6 ls f12">{live_dot(L_OK, 7)}live</span></div>
  {feed([_event(e) for e in EVENTS], 28, 6)}
</div>"""

    main = f'<div class="col g14 grow">{head}{numbers}{table}{week}</div>'
    rail = f'<div class="col g12" style="width:326px;flex-shrink:0">{pairing}{engine}{mcp}{activity}</div>'
    return window(f'<div class="row g20" style="height:100%;box-sizing:border-box;padding:18px 20px;align-items:stretch;color:{L_TEXT}">{main}{rail}</div>',
                  light=True, win_style=f"background:{L_BG};color:{L_TEXT}")
