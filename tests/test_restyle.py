"""Rewriting a finished dictation in another style."""
from unittest.mock import MagicMock, patch

import pytest

from services.cleanup import restyle as module
from services.cleanup.cleanup_profiles import STANDARD_CLEANUP, STARTER_PROFILES


def _cleaner(**kwargs):
    cleaner = MagicMock()
    cleaner.__enter__.return_value = cleaner
    cleaner.is_available.return_value = kwargs.get("available", True)
    cleaner.last_error = kwargs.get("error")
    cleaner.cleanup.return_value = "Dear Sam, thanks."
    return cleaner


def test_the_profiles_instructions_reach_the_cleanup_model():
    cleaner = _cleaner()
    with patch.object(module, "TranscriptCleanup", return_value=cleaner):
        assert module.restyle("um thanks sam", STARTER_PROFILES[1]) == "Dear Sam, thanks."
    call = cleaner.cleanup.call_args
    assert "um thanks sam" in call.args[0]
    assert STARTER_PROFILES[1].instructions in call.kwargs["system_prompt"]
    cleaner.__exit__.assert_called_once()


def test_standard_cleanup_uses_the_cleanup_settings_prompt():
    cleaner = _cleaner()
    with patch.object(module, "TranscriptCleanup", return_value=cleaner):
        module.restyle("um thanks sam", STANDARD_CLEANUP)
    assert "Output instructions" not in cleaner.cleanup.call_args.kwargs["system_prompt"]


@pytest.mark.parametrize("state, says", [
    ({"available": False}, "Set up"), ({"error": "timeout"}, "didn't answer")])
def test_a_provider_problem_is_reported(state, says):
    with patch.object(module, "TranscriptCleanup", return_value=_cleaner(**state)), \
            pytest.raises(module.RestyleError, match=says):
        module.restyle("words", STANDARD_CLEANUP)
