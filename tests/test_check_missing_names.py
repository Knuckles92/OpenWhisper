"""The CI check for calls to names that don't exist (scripts/check_missing_names.py)."""

from collections import Counter

from scripts import check_missing_names as check

# What mypy said about the three crashes 2.9.21 shipped with.
SHIPPED = """\
ui_qt/ui_controller.py:3351: error: Module "ui_qt.widgets.hotkey_bindings" has no attribute "hotkey_display_name"  [attr-defined]
ui_qt/dialogs/guided_setup.py:811: error: Module "ui_qt.dialogs.import_models_dialog" has no attribute "import_existing_models"; maybe "discover_existing_models"?  [attr-defined]
ui_qt/dialogs/history_entry_dialog.py:531: error: "TranscriptViewerDialog" has no attribute "set_source"  [attr-defined]
"""


def test_the_shipped_crashes_are_reported():
    found = check.parse(SHIPPED)
    assert {path for path, _message in found} == {
        "ui_qt/ui_controller.py",
        "ui_qt/dialogs/guided_setup.py",
        "ui_qt/dialogs/history_entry_dialog.py",
    }
    assert check.new_problems(found, Counter()) == found


def test_other_typing_errors_and_known_stub_gaps_are_left_out():
    assert check.parse(
        'a.py:1: error: Incompatible return value type (got "int", expected "str")  [return-value]\n'
        'a.py:2: error: Item "None" of "QLayout | None" has no attribute "addWidget"  [union-attr]\n'
        'a.py:3: error: "None" has no attribute "start"  [attr-defined]\n'
        'a.py:4: error: Too many arguments for "connect" of "pyqtBoundSignal"  [call-arg]\n'
        "a.py:5: note: See https://mypy.readthedocs.io\n"
    ) == {}


def test_moving_code_is_not_new_but_another_use_is():
    line = '{}:{}: error: "Page" has no attribute "gone"  [attr-defined]\n'
    baseline = check.read_baseline(check.format_baseline(check.parse(line.format("a.py", 10))))

    assert not check.new_problems(check.parse(line.format("a.py", 90)), baseline)
    assert check.new_problems(check.parse(line.format("b.py", 10)), baseline)
    twice = check.parse(line.format("a.py", 10) + line.format("a.py", 90))
    assert list(check.new_problems(twice, baseline).values()) == [{10, 90}]


def test_a_changed_suggestion_or_a_windows_path_is_the_same_report():
    plain = 'ui_qt/a.py:1: error: "Page" has no attribute "gone"  [attr-defined]\n'
    suggested = 'ui_qt\\a.py:1: error: "Page" has no attribute "gone"; maybe "done"?  [attr-defined]\n'
    assert check.parse(plain) == check.parse(suggested)


def test_another_platforms_library_is_not_a_missing_name():
    windows_only = check.parse('a.py:1: error: Module has no attribute "WinDLL"  [attr-defined]\n')
    nowhere = check.parse('a.py:2: error: Module has no attribute "WinDLLL"  [attr-defined]\n')
    ours = check.parse('w.py:3: error: "Hook" has no attribute "gone"  [attr-defined]\n')

    linux = {**windows_only, **nowhere}
    # Code under ``if sys.platform == "win32"`` is only read on that platform.
    windows = {**nowhere, **ours}
    assert check.merge([linux, windows]) == {**nowhere, **ours}


def test_the_committed_baseline_reads_back_unchanged():
    text = check.BASELINE.read_text(encoding="utf-8")
    entries = check.read_baseline(text)
    assert entries
    assert check.format_baseline({p: set(range(n)) for p, n in entries.items()}) == text
