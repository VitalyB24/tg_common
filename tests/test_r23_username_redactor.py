"""Tests for tg_common.bot_runtime.resolve_bot_username with a redactor that raises.

The line about a failed `getMe` is written inside the handler of that failure.
A redactor that raises there must not turn a start without network into a
start that fails: the fallback username is answered all the same, and the line
names the type of the error alone - never its text, which can carry the token
URL."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.bot_runtime import resolve_bot_username


class _Log:
    def __init__(self):
        self.records = []

    def info(self, msg, *a, **k):
        self.records.append(("info", msg % a if a else msg))

    def warning(self, msg, *a, **k):
        self.records.append(("warning", msg % a if a else msg))


def _tg_down(method, **kw):
    raise OSError("down https://api.telegram.org/bot1:SECRET/getMe")


def _text_only_redact(text):
    if not isinstance(text, str):
        raise TypeError(f"expected a string, got {type(text).__name__}")
    return text.replace("1:SECRET", "***")


def test_a_redactor_that_raises_still_gives_the_fallback_username():
    log = _Log()
    assert resolve_bot_username(_tg_down, log, fallback="fb", redact=_text_only_redact) == "fb"
    assert log.records == [("warning", "getMe failed (<OSError>), using fallback BOT_USERNAME='fb'")]


def test_a_redactor_that_works_is_still_the_one_that_writes_the_line():
    log = _Log()
    assert resolve_bot_username(_tg_down, log, fallback="fb",
                                redact=lambda e: _text_only_redact(str(e))) == "fb"
    assert log.records == [("warning", "getMe failed (down https://api.telegram.org/bot***/getMe), "
                                       "using fallback BOT_USERNAME='fb'")]
