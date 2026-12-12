# /// openwhisper
# {
#   "api": 1,
#   "id": "openwhisper.separate-dictations",
#   "name": "Separate dictations",
#   "version": "1.0.0",
#   "description": "Append 0, 1 or 2 line breaks in the listed writing apps. Use comma-separated app IDs. Avoid terminals, where pasted newlines can run commands.",
#   "triggers": ["after_cleanup"],
#   "ranges": {"line_breaks": [0, 2]},
#   "options": {
#     "line_breaks": 2,
#     "writing_apps": "notepad.exe, winword.exe, com.apple.textedit, com.apple.notes, org.gnome.texteditor, gedit, kate, org.kde.kate, obsidian, obsidian.exe, md.obsidian"
#   }
# }
# ///


def handle(request, options):
    app = request.get("app") or {}
    app_id = app.get("id", "").lower()
    allowed = {item.strip().lower() for item in options["writing_apps"].split(",")}
    if request["mode"] != "dictation" or not app_id or app_id not in allowed:
        return {}
    count = options["line_breaks"]
    if count not in (1, 2):
        return {}
    return {"text": request["text"] + "\n" * count}
