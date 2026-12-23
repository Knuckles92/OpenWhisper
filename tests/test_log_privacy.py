"""What the export check finds in a log, and what it leaves alone."""
import pytest

from services.system.log_privacy import (
    ADDRESS,
    COMPUTER,
    CUSTOM,
    DEVICE,
    FILE,
    KINDS,
    SECRET,
    USER,
    KnownNames,
    LogPrivacy,
)


def _line(message, logger="services.audio.recorder", level="INFO"):
    return f"2026-12-22 16:07:33,845 - {level} - {logger} - {message}\n"


def _clean(*texts, known=None, words=()):
    return LogPrivacy(texts, known, words=words).redacted_text(KINDS)


def test_hides_the_user_and_the_recording_but_keeps_the_app_folder():
    line = _line(
        r"Audio saved to C:\Users\dana\AppData\Local\OpenWhisper\recordings"
        r"\recording_20261222_160651.wav at 2026-12-22 16:07:33 - 10 sample frames"
    )
    assert _clean(line) == _line(
        r"Audio saved to C:\Users\[user]\AppData\Local\OpenWhisper\recordings"
        r"\[file] at 2026-12-22 16:07:33 - 10 sample frames"
    )


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            r"Processing uploaded audio file: D:\Acme merger\board call.mp3",
            "Processing uploaded audio file: [file]",
        ),
        (
            "Re-transcribing audio file: /home/dana/Acme merger/board call.mp3",
            "Re-transcribing audio file: /home/[user]/[file]",
        ),
        ("Audio preview: board call, final.mp3, 2.31 MB, 80 s", "Audio preview: [file], 2.31 MB, 80 s"),
        (
            r"Failed: [Errno 2] No such file: 'C:\\Users\\dana\\Acme merger\\call.mp3'",
            r"Failed: [Errno 2] No such file: 'C:\\Users\\[user]\\[file]'",
        ),
        ("Batch file board call.mp3 failed: boom", "Batch file [file] failed: boom"),
    ],
)
def test_file_names_with_spaces_go_whole(message, expected):
    assert _clean(_line(message)) == _line(expected)


def test_tracebacks_keep_their_source_files():
    text = _line("Transcription failed", level="ERROR") + (
        "Traceback (most recent call last):\n"
        '  File "/Users/dana/OpenWhisper/services/audio/recorder.py", line 12, in run\n'
        "RuntimeError: boom\n"
    )
    cleaned = _clean(text)
    assert "dana" not in cleaned
    assert '/Users/[user]/OpenWhisper/services/audio/recorder.py", line 12' in cleaned


def test_learns_computers_and_devices_from_the_apps_own_messages():
    texts = [
        _line("Remote engine client Kitchen iMac dropped after an error", "services.remote_asr.host"),
        _line("Pairing request from \"Dana's Mac\" at 192.168.1.20: accepted", "services.remote_asr.host"),
        _line("Yeti Stereo stopped delivering audio; recording continues on Realtek Array"),
        _line("Microphone device: Blue Snowball (index 3, 48000 Hz, 1 ch)", "meeting.capture.devices"),
        _line("Kitchen iMac and Yeti Stereo came up again", "meeting.engine"),
    ]
    privacy = LogPrivacy(texts)
    cleaned = privacy.redacted_text(KINDS)
    for name in ("Kitchen", "Dana's Mac", "192.168", "Yeti", "Realtek", "Snowball"):
        assert name not in cleaned
    assert privacy.counts() == {COMPUTER: 3, ADDRESS: 1, DEVICE: 4}
    # The time, level and logger still lead every line.
    assert all(line.startswith("2026-12-22 16:07:33,845 - INFO - ") for line in cleaned.splitlines())


def test_windows_line_endings_are_not_part_of_a_name():
    texts = [
        _line("Installing CUDA for paired computer Kitchen iMac").replace("\n", "\r\n"),
        _line("Uploaded audio file not found: D:/board call.mp3").replace("\n", "\r\n"),
        _line("Kitchen iMac is back"),
    ]
    assert _clean(*texts) == (
        _line("Installing CUDA for paired computer [computer]").replace("\n", "\r\n")
        + _line("Uploaded audio file not found: [file]").replace("\n", "\r\n")
        + _line("[computer] is back")
    )


def test_the_default_input_is_not_a_device_name():
    line = _line("the default input stopped delivering audio; recording continues on input device 3")
    assert _clean(line) == line


def test_finds_known_names_anywhere_but_not_inside_words():
    known = KnownNames(users=["dana"], computers=["studio"], devices=["Yeti"])
    line = _line("Dana opened studio with the Yeti; bandanas and studios stay")
    assert _clean(line, known=known) == _line(
        "[user] opened [computer] with the [device]; bandanas and studios stay"
    )


def test_an_everyday_account_name_is_only_hidden_in_paths():
    known = KnownNames(users=["info", "Al"])
    line = _line(r"info: Al read C:\Users\info\x")
    assert _clean(line, known=known) == _line(r"info: Al read C:\Users\[user]\x")


def test_addresses_and_secrets():
    line = _line(
        "sent to dana@example.com at 100.64.0.7 and fd7a:115c:a1e0::1, key sk-proj-abcdef0123456789, "
        "Authorization: Bearer abcdefgh12345678, listening on 127.0.0.1:8765"
    )
    privacy = LogPrivacy([line])
    cleaned = privacy.redacted_text(KINDS)
    assert privacy.counts() == {ADDRESS: 3, SECRET: 2}
    assert "127.0.0.1:8765" in cleaned
    assert "Bearer [key]" in cleaned


def test_showing_file_names_still_hides_whose_they_are():
    line = _line("Re-transcribing audio file: /home/dana/notes from dana.mp3")
    shown = LogPrivacy([line], KnownNames(users=["dana"])).redacted_text({USER})
    assert shown == _line("Re-transcribing audio file: /home/[user]/notes from [user].mp3")


def test_a_name_inside_a_file_name_leaves_no_part_of_it_showing():
    line = _line("Saved recording: call with studio today.wav")
    cleaned = _clean(line, known=KnownNames(computers=["studio"]))
    assert "call with" not in cleaned and "today" not in cleaned


def test_added_words_win_over_other_kinds_and_can_be_taken_back():
    line = _line("Batch file Acme call.mp3 failed: acme")
    privacy = LogPrivacy([line])
    privacy.set_words(["  ACME ", ""])
    assert privacy.words == ("ACME",)
    assert privacy.counts() == {CUSTOM: 2, FILE: 1}
    assert privacy.redacted_text({CUSTOM}) == _line("Batch file [hidden] call.mp3 failed: [hidden]")
    privacy.set_words([])
    assert privacy.counts() == {FILE: 1}


def test_nothing_hidden_gives_the_text_back_and_spans_follow_the_replacements():
    texts = [_line(r"Audio saved to C:\Users\dana\a.wav at 2026-12-22 16:07:33"), "plain\n"]
    privacy = LogPrivacy(texts)
    assert privacy.redacted_text(set()) == "".join(texts)
    cleaned, spans = privacy.redacted(0, KINDS)
    assert [cleaned[s.start:s.end] for s in spans] == ["[user]", "[file]"]
