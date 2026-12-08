"""Write every Host Mode option as a standalone page and as a canvas artboard.

    python3 build.py [canvas_root]

Standalone pages land in ``../options``. With ``canvas_root`` the same markup
is also written as design-canvas artboards under ``<canvas_root>/project``.
"""
from __future__ import annotations

import datetime
import importlib
import json
import os
import pathlib
import sys

import lib

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE.parent / "options"

#: (number, module, canvas file stem, name, one-line idea)
OPTIONS = [
    ("01", "opt01", "Main", "Bento deck", "Everything on one screen in sized tiles"),
    ("02", "opt02", "02-Constellation", "Constellation", "The host at the centre, computers in orbit by network"),
    ("03", "opt03", "03-Signal-flow", "Signal flow", "Audio in, engine, text out, drawn as a pipeline"),
    ("04", "opt04", "04-Console", "Console", "A dense monospace status board with a log tail"),
    ("05", "opt05", "05-Swimlanes", "Swimlanes", "The session as a timeline, one lane per computer"),
    ("06", "opt06", "06-Ambient", "Ambient", "One calm sentence you can read from across the room"),
    ("07", "opt07", "07-Roster", "Roster", "Computers down the left, detail for the one you pick"),
    ("08", "opt08", "08-Instruments", "Instruments", "Speed, connections and storage as gauges"),
    ("09", "opt09", "09-Rack", "Rack", "The host as a rack of labelled units with status lights"),
    ("10", "opt10", "10-Daylight", "Daylight ledger", "The light theme, as a table of computers and a week of activity"),
]

FONTS = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
         '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;700&display=swap" rel="stylesheet">')

STANDALONE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Host Mode {num} · {name}</title>
<style>
html,body{{margin:0;background:#0b0b0c}}
body{{min-height:100vh;display:flex;align-items:center;justify-content:center}}
button{{font-family:inherit}}
{frames}
</style>
</head>
<body>
{markup}
</body>
</html>
"""

ARTBOARD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Host Mode {num}: {name}</title>
<script src="./support.js"></script>
</head>
<body>
<x-dc>
<helmet>
{fonts}
<style>
body{{margin:0}}
{frames}
</style>
</helmet>
{markup}
</x-dc>
<script type="text/x-dc" data-dc-script data-props='{{"$preview":{{"width":{w},"height":{h}}}}}'>
class Component extends DCLogic {{
renderVals() {{
return {{}};
}}
}}
</script>
</body>
</html>
"""


def render(module_name: str) -> tuple[str, str]:
    module = importlib.import_module(module_name)
    classes, frames = lib.split_css(lib.BASE_CSS + getattr(module, "CSS", ""))
    markup = lib.inline(module.render(), classes)
    if "{{" in markup or "/>" in markup:
        raise ValueError(f"{module_name}: markup holds a template hole or a self-closed tag")
    return markup, frames


def main() -> None:
    canvas = pathlib.Path(sys.argv[1]).resolve() / "project" if len(sys.argv) > 1 else None
    only = set(sys.argv[2:])
    OUT.mkdir(exist_ok=True)
    built = []
    for num, module_name, stem, name, idea in OPTIONS:
        if only and num not in only:
            continue
        try:
            markup, frames = render(module_name)
        except ModuleNotFoundError as error:
            if error.name != module_name:
                raise
            continue
        slug = name.lower().replace(" ", "-")
        (OUT / f"{num}-{slug}.html").write_text(
            STANDALONE.format(num=num, name=name, frames=frames, markup=markup), encoding="utf-8")
        if canvas is not None:
            canvas.mkdir(parents=True, exist_ok=True)
            (canvas / f"{stem}.dc.html").write_text(
                ARTBOARD.format(num=num, name=name, fonts=FONTS, frames=frames, markup=markup,
                                w=lib.W, h=lib.H), encoding="utf-8")
        built.append((num, stem, name, idea, len(markup)))
        print(f"{num} {name}: {len(markup):,} characters")
    if canvas is not None and not only:
        write_index(canvas, built)


TODAY = """<div style="width: 780px; height: 780px; background: #1c1c1e">
<img src="{blob}" alt="The current Host Mode page, showing the status card, four stat tiles, Engine and Connected now" style="width: 780px; height: 780px; display: block">
</div>"""


def write_index(canvas: pathlib.Path, built: list) -> None:
    """Two rows of five, 80 px apart, under one title; today's page to their left."""
    gap_x, gap_y, per_row = 80, 160, 5
    boards, order = {}, []
    # The uploaded screenshot of the current page, when its canvas address is given.
    blob = os.environ.get("HOST_MODE_TODAY_BLOB", "")
    if blob:
        (canvas / "00-Today.dc.html").write_text(
            ARTBOARD.format(num="00", name="Today", fonts="", frames="", markup=TODAY.format(blob=blob), w=780, h=780)
            .replace("Host Mode 00: Today", "Host Mode today"), encoding="utf-8")
    for index, (num, stem, name, idea, _size) in enumerate(built):
        path = f"{stem}.dc.html"
        boards[path] = {
            "x": (index % per_row) * (lib.W + gap_x),
            "y": (index // per_row) * (lib.H + gap_y),
            "w": lib.W, "h": lib.H,
            "title": f"{num} · {name}: {idea}",
        }
        order.append(path)
    if blob:
        boards["00-Today.dc.html"] = {"x": -(780 + gap_x), "y": 0, "w": 780, "h": 780,
                                      "title": "Today: the current page in its default 780 × 780 window"}
        order.append("00-Today.dc.html")
    index_path = canvas / "canvas.json"
    created = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if index_path.exists():
        created = json.loads(index_path.read_text())["createdOnFiles"]["at"]
    row_w = per_row * lib.W + (per_row - 1) * gap_x
    data = {
        "v": 3,
        "createdOnFiles": {"v": 1, "at": created},
        "title": "Host Mode page — 10 looks",
        "launch": {"view": "canvas"},
        "pages": [],
        "boards": boards,
        "order": order,
        "notes": {
            "heading": {"x": 0, "y": -300, "text": "Host Mode page — 10 looks", "kind": "title1", "maxW": row_w},
        },
        "designSystems": [],
    }
    index_path.write_text(json.dumps(data, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
