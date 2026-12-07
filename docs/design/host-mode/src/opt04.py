"""04 · Console: a dense monospace status board with a log tail, for people who like a terminal."""
from lib import (
    ACCENT_SOFT,
    BORDER_STRONG,
    BORDER_SUB,
    CLIENTS,
    CYAN,
    DANGER_SOFT,
    dot,
    eq,
    EVENTS,
    feed,
    HOST,
    MUTED,
    odometer,
    OFFLINE,
    PURPLE_TEXT,
    SEC,
    SESSION_BARS,
    SOFT,
    SUCCESS,
    SURFACE,
    WARNING,
    window,
)

CSS = """
.con{font-family:'JetBrains Mono', ui-monospace, Menlo, Consolas, monospace;font-size:12px;line-height:1.5;color:#d1d1d6}
.panel{position:relative;border:1px solid #48484a;border-radius:6px;box-sizing:border-box;padding:16px 14px 12px 14px;min-width:0;min-height:0}
.ptitle{position:absolute;left:10px;top:-9px;background:#161618;padding:0 6px;font-size:11px;font-weight:700;letter-spacing:.08em;color:#98989d;margin:0;line-height:16px;font-family:inherit}
.th{font-size:11px;color:#98989d;letter-spacing:.04em}
.kv{display:flex;justify-content:space-between;gap:12px;height:22px;align-items:center}
.key{font-family:inherit;font-size:11px;font-weight:700;color:#ffffff;background:#3a3a3c;border:1px solid #545456;border-radius:4px;min-width:20px;height:20px;display:inline-flex;align-items:center;justify-content:center;padding:0 5px;box-sizing:border-box}
.hint{font-family:inherit;font-size:12px;color:#d1d1d6;background:transparent;border:none;padding:0;display:inline-flex;align-items:center;gap:7px;cursor:pointer}
@keyframes ow-caret{0%,49%{opacity:1}50%,100%{opacity:0}}
"""

BLOCKS = "▁▂▃▄▅▆▇█"


def _blocks(values) -> str:
    top = max(max(values), 1)
    return "".join(BLOCKS[min(7, int(v / top * 7.99))] if v else "·" for v in values)


COLS = "grid-template-columns:22px minmax(0,1.2fr) 74px 104px minmax(0,1fr) 42px 56px 70px 104px"


def _client(c: dict, online: bool) -> str:
    busy = bool(c.get("busy"))
    if busy:
        state = f'<span class="row g6 tcyan w7">{eq(CYAN, 4, 11, 2, 2)}transcribing</span>'
    elif online:
        state = f'<span class="tok">idle</span><span class="tsec"> {c["conn"]}</span>'
    else:
        state = f'<span class="tsec">{c["state"].replace("Seen", "seen")}</span>'
    mark = dot(CYAN if busy else (SUCCESS if online else MUTED), 7)
    name = "thead w7" if online else "tsec"
    n = c.get("n", 0)
    return (f'<div style="display:grid;{COLS};align-items:center;height:30px;border-top:1px solid {BORDER_SUB}">'
            f'<span>{mark}</span><span class="{name} ell">{c["name"]}</span><span class="tsec">{c["via"].lower()}</span>'
            f'<span class="tbody">{c["addr"] or "—"}</span><span class="ell">{state}</span>'
            f'<span class="tbody" style="text-align:right">{n if online else "—"}</span>'
            f'<span class="tbody" style="text-align:right">{c.get("audio", "—") if online else "—"}</span>'
            f'<span class="tsec" style="text-align:right">{c.get("last") or "—"}</span>'
            f'<span style="text-align:right;color:{CYAN if busy else SEC};letter-spacing:.5px">{_blocks(c["trend"]) if online else ""}</span></div>')


LEVEL = {"ok": ("OK  ", SUCCESS), "fail": ("FAIL", DANGER_SOFT), "conn": ("CONN", ACCENT_SOFT), "pair": ("PAIR", PURPLE_TEXT), "switch": ("ENG ", WARNING), "disc": ("DISC", SEC)}


def _log(e) -> str:
    when, kind, name, what = e
    label, color = LEVEL[kind]
    return (f'<span class="tsec noshrink" style="width:64px;padding-left:6px">{when}</span>'
            f'<span class="noshrink w7" style="width:44px;color:{color};white-space:pre">{label}</span>'
            f'<span class="thead noshrink ell" style="width:170px">{name}</span>'
            f'<span class="tbody ell">{what}</span>')


def _kv(key: str, value: str, tone: str = "thead") -> str:
    return f'<div class="kv"><span class="tsec">{key}</span><span class="{tone} w7">{value}</span></div>'


def render() -> str:
    h = HOST
    status = f"""
<div class="row g16" style="height:30px;flex-shrink:0;background:{SURFACE};border:1px solid {BORDER_STRONG};border-radius:6px;padding:0 12px 0 0;overflow:hidden">
  <span class="row g8 w7" style="background:{SUCCESS};color:#0b2912;height:100%;padding:0 12px">{dot("#0b2912", 7, "animation:ow-pulse 1.6s ease-in-out infinite")}SHARING</span>
  <h1 class="thead w7" style="margin:0;font-size:12px;font-family:inherit">{h["engine"]}</h1>
  <span class="tsec">{h["device"].lower()}/{h["compute"]} · live preview</span>
  <span class="grow"></span>
  <span class="tsec">host</span><span class="tbody">{h["name"]}</span>
  <span class="tsec">lan</span><span class="tbody">{h["lan"]}</span>
  <span class="tsec">ts</span><span class="tbody">{h["ts"]}</span>
  <span class="tsec">up</span><span class="tok w7">{h["uptime"]}</span>
</div>"""

    clients = f"""
<div class="panel" style="grid-column:1;grid-row:1">
  <h2 class="ptitle">CLIENTS 3/4</h2>
  <div class="th" style="display:grid;{COLS};height:22px;align-items:center">
    <span></span><span>NAME</span><span>VIA</span><span>ADDRESS</span><span>STATE</span>
    <span style="text-align:right">REQ</span><span style="text-align:right">AUDIO</span><span style="text-align:right">LAST</span>
    <span style="text-align:right">LAST 3 H</span></div>
  {"".join(_client(c, True) for c in CLIENTS)}{_client(dict(OFFLINE[0], trend=[0]), False)}
</div>"""

    session = f"""
<div class="panel" style="grid-column:2;grid-row:1">
  <h2 class="ptitle">SESSION since {h["since"]}</h2>
  {_kv("transcriptions", odometer("14"))}
  {_kv("audio", h["audio"])}
  {_kv("speed", h["speed"] + " real time")}
  {_kv("per request", h["per_request"])}
  {_kv("live previews", str(h["previews"]))}
  {_kv("failed", "1", "tbad")}
  <div class="kv"><span class="tsec">per 15 min</span><span style="color:{ACCENT_SOFT};letter-spacing:1px">{_blocks(SESSION_BARS)}</span></div>
</div>"""

    log = f"""
<div class="panel" style="grid-column:1;grid-row:2;padding:16px 8px 8px 8px">
  <h2 class="ptitle">LOG</h2>
  {feed([_log(e) for e in EVENTS], 27, 12)}
  <div class="row g6" style="padding-left:6px;height:24px"><span class="tok w7">&gt;</span>
    <span style="width:8px;height:15px;background:{SOFT};animation:ow-caret 1.1s steps(1) infinite"></span></div>
</div>"""

    meter = "█" * 1 + "░" * 21
    right = f"""
<div class="col g16" style="grid-column:2;grid-row:2;min-height:0">
  <div class="panel">
    <h2 class="ptitle">ENGINE</h2>
    <div class="kv"><span class="row g8 thead w7"><span class="tok">▶</span>{h["engine"]}</span><span class="tok w7">serving</span></div>
    <div class="kv"><span class="row g8 tbody"><span style="color:transparent">▶</span>{h["other_model"]}</span><span class="tsec">ready</span></div>
  </div>
  <div class="panel">
    <h2 class="ptitle">PAIRING</h2>
    {_kv("identity", h["ident"])}
    {_kv("tailscale", "dana@example.com · no code", "tbody")}
    {_kv("code", "none open · press P", "tsec")}
  </div>
  <div class="panel grow">
    <h2 class="ptitle">MCP · STORAGE</h2>
    <div class="kv"><span class="tsec">mcp</span><span class="row g8">{dot(SUCCESS, 7)}<span class="tok w7">running</span><span class="tbody">127.0.0.1:8765/mcp</span></span></div>
    <div class="kv"><span class="tsec">records</span><span class="thead w7">{h["stored"]} / {h["quota"]}</span></div>
    <div class="kv"><span style="color:{PURPLE_TEXT};letter-spacing:0">{meter}</span><span class="tsec">2%</span></div>
    {_kv("disk free", h["free"], "tbody")}
    {_kv("last 7 days", h["week_requests"] + " req · " + h["week_words"] + " words", "tbody")}
    <div class="kv"><span class="tsec">by day</span><span style="color:{ACCENT_SOFT};letter-spacing:3px">{_blocks([212, 190, 240, 178, 38, 62, 264])}</span></div>
  </div>
</div>"""

    keys = "".join(f'<button class="hint"><span class="key">{k}</span>{label}</button>' for k, label in (
        ("S", "stop sharing"), ("P", "pair a computer"), ("M", "switch model"), ("C", "copy agent prompt"),
        ("T", "full stats"), (",", "settings")))
    footer = f'<div class="row g24" style="height:24px;flex-shrink:0;padding:0 2px">{keys}</div>'

    body = (f'<div style="display:grid;grid-template-columns:minmax(0,1fr) 340px;grid-template-rows:186px minmax(0,1fr);gap:20px 16px;'
            f'flex:1 1 0;min-height:0;padding-top:8px">{clients}{session}{log}{right}</div>')
    return window(f'<div class="con col g12" style="height:100%;box-sizing:border-box;padding:14px 16px 12px 16px;background:#161618">'
                  f'{status}{body}{footer}</div>')
