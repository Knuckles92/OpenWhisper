"""The PowerShell example filter, run the way OpenWhisper runs a program filter."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "hooks" / "pause-paragraphs.ps1"
SHELLS = [name for name in ("powershell", "pwsh") if shutil.which(name)]

pytestmark = pytest.mark.skipif(not SHELLS, reason="PowerShell is not installed")


def run(shell, request, *args):
    policy = ["-ExecutionPolicy", "Bypass"] if shell == "powershell" else []
    done = subprocess.run(
        [shutil.which(shell), "-NoProfile", *policy, "-File", str(SCRIPT), *args],
        input=json.dumps(request, ensure_ascii=False).encode("utf-8"),
        capture_output=True, timeout=60, check=True)
    return json.loads(done.stdout.decode("utf-8"))


def request(text, *timed, app="notepad.exe", key="words"):
    return {"mode": "dictation", "app": {"id": app}, "text": text,
            key: [{"text": t, "start_s": s, "end_s": e} for t, s, e in timed]}


# Polish words check that the text survives the pipe as UTF-8.
TEXT = "Za\u017c\u00f3\u0142\u0107 g\u0119\u015bl\u0105. Ja\u017a, ja\u017a."
WORDS = (("Za\u017c\u00f3\u0142\u0107", 0.0, 0.5), ("g\u0119\u015bl\u0105.", 0.5, 1.0),
         ("Ja\u017a,", 2.0, 2.4), ("ja\u017a.", 3.3, 3.8))


@pytest.mark.parametrize("shell", SHELLS)
def test_a_pause_inside_a_segment_starts_a_paragraph(shell):
    reply = run(shell, request(TEXT, *WORDS), "-MinPauseMs", "1000")
    assert reply == {"text": TEXT.replace(". Ja", ".\n\nJa")}


@pytest.mark.parametrize("shell", SHELLS)
def test_the_threshold_is_in_milliseconds(shell):
    reply = run(shell, request(TEXT, *WORDS), "-MinPauseMs", "950")
    assert reply["text"].count("\n\n") == 1


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("seconds", ["0.7", "0,7"])
def test_seconds_typed_by_mistake_fail_so_the_text_is_kept(shell, seconds):
    with pytest.raises(subprocess.CalledProcessError):
        run(shell, request(TEXT, *WORDS), "-MinPauseMs", seconds)


@pytest.mark.parametrize("shell", SHELLS)
def test_signal_gets_paragraphs_from_0_7_seconds_by_default(shell):
    assert run(shell, request(TEXT, *WORDS, app="signal.exe"))["text"].count("\n\n") == 2


@pytest.mark.parametrize("shell", SHELLS)
def test_the_log_records_pauses_but_no_words(shell, tmp_path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    run(shell, request(TEXT, *WORDS), "-Log")
    logged = (tmp_path / "openwhisper-pauses.log").read_text(encoding="utf-8", errors="replace")
    assert "breaks 2 | pauses (ms): 1000 900" in logged
    assert not any(word in logged for word, _, _ in WORDS)


@pytest.mark.parametrize("shell", SHELLS)
def test_threshold_apps_and_missing_timings(shell):
    assert run(shell, request(TEXT, *WORDS), "-MinPauseMs", "800")["text"].count("\n\n") == 2
    assert run(shell, request(TEXT, *WORDS), "-MinPauseMs", "2000") == {}
    assert run(shell, request(TEXT, *WORDS, app="cmd.exe")) == {}
    assert "text" in run(shell, request(TEXT, *WORDS, app="cmd.exe"), "-Apps", "*")
    assert run(shell, {"mode": "dictation", "app": None, "text": TEXT}) == {}
    assert run(shell, request("Other words.", *WORDS)) == {}
    segments = request("One. Two.", ("One.", 0.0, 1.0), ("Two.", 4.0, 5.0), key="segments")
    assert run(shell, segments) == {"text": "One.\n\nTwo."}
