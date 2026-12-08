"""Tests for tg_common.log_redact.mask_value: a scrubber that masks one secret
value - the bot's /auth code - wherever it stands in a log line. The "/auth ***"
prefix mask of a handler covers the exact command only; the code typed any
other way (bare, inside a sentence, in the repr of a whole update) is caught by
value: as typed and in both spellings %r can give it. The value is read on
every call, an empty one masks nothing, and the scrubber plugs into
make_redactor as its `extra`."""
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.log_redact import RedactingFormatter, make_redactor, mask_value
from tg_common.testing import FAKE_TOKEN


def test_masks_the_value_as_typed_wherever_it_stands():
    scrub = mask_value(lambda: "s3cret-code")
    assert scrub("s3cret-code") == "***"
    assert scrub("auth s3cret-code please, s3cret-code!") == "auth *** please, ***!"
    assert scrub("nothing to hide") == "nothing to hide"


def test_masks_both_spellings_repr_gives_a_value_with_a_quote():
    code = "p'q"
    scrub = mask_value(lambda: code)
    double_quoted = "denied text=%r" % ("/auth " + code,)             # "…p'q" - the quote as typed
    single_quoted = "denied text=%r" % ('/auth "' + code + '"',)      # '…p\'q…' - the quote escaped
    assert "p'q" in double_quoted and "p\\'q" in single_quoted        # the two spellings are real
    for line in (double_quoted, single_quoted):
        masked = scrub(line)
        assert "***" in masked
        assert "p'q" not in masked and "p\\'q" not in masked and "q" not in masked.replace("quoted", "")


@pytest.mark.parametrize("code", ["back\\slash", "tab\there", "line\nbreak", "both'and\"quotes",
                                  "пароль", "plain-Code_123"])
def test_masks_the_value_inside_the_repr_of_a_larger_object(code):
    scrub = mask_value(lambda: code)
    update = {"message": {"chat": {"id": 5}, "text": "/auth " + code}}
    for line in ("upd=%r" % (update,), "text=%r" % (code,), "text=%s" % (code,),
                 "text=%r" % ("say '" + code + "'",), "text=%r" % ('say "' + code + '" and \'more\'',)):
        masked = scrub(line)
        assert "***" in masked, line
        assert code not in masked and repr(code)[1:-1] not in masked, line


def test_an_escaped_spelling_leaves_no_stray_backslash_of_the_value():
    scrub = mask_value(lambda: "it's")
    assert scrub("text=%r" % ('"' + "it's",)) == "text='\"***'"


@pytest.mark.parametrize("value", ["", None, "   ", 0])
def test_an_empty_value_masks_nothing(value):
    scrub = mask_value(lambda: value)
    assert scrub("the text stays as it is") == "the text stays as it is"
    assert scrub("") == ""


def test_the_value_is_read_on_every_call():
    holder = {"code": ""}
    scrub = mask_value(lambda: holder["code"])
    assert scrub("first then second") == "first then second"          # not set yet: nothing masked
    holder["code"] = "first"
    assert scrub("first then second") == "*** then second"
    holder["code"] = "second"                                         # rotated: the new one is masked
    assert scrub("first then second") == "first then ***"


def test_the_value_is_stripped_and_may_be_any_object_with_a_text_form():
    assert mask_value(lambda: "  padded  ")("a padded b") == "a *** b"
    assert mask_value(lambda: 123456)("code 123456 typed") == "code *** typed"


def test_the_mask_can_be_chosen():
    assert mask_value(lambda: "s3cret", mask="<auth-code>")("x s3cret y") == "x <auth-code> y"


def test_plugs_into_make_redactor_next_to_the_token():
    redact = make_redactor(FAKE_TOKEN, extra=mask_value(lambda: "s3cret"), mask="***")
    line = f"POST https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage text='/Auth s3cret' key={FAKE_TOKEN}"
    out = redact(line)
    assert "s3cret" not in out and FAKE_TOKEN not in out
    assert out == "POST https://api.telegram.org/bot***/sendMessage text='/Auth ***' key=***"


def test_masks_the_value_in_a_formatted_log_record_with_its_arguments_and_traceback():
    formatter = RedactingFormatter("%(levelname)s %(message)s",
                                   redact=make_redactor(extra=mask_value(lambda: "it's s3cret")))
    try:
        raise ValueError("bad code: it's s3cret")
    except ValueError:
        record = logging.LogRecord("bot", logging.WARNING, __file__, 1, "Denied chat_id=%s text=%r",
                                   (5, 'he said "it\'s s3cret"'), sys.exc_info())
    out = formatter.format(record)
    assert "s3cret" not in out
    assert out.startswith("WARNING Denied chat_id=5 text='he said \"***\"'")
    assert "ValueError: bad code: ***" in out


def test_a_failing_value_getter_degrades_to_the_base_masking_under_make_redactor(caplog):
    def broken():
        raise NameError("AUTH_CODE is not bound yet")

    redact = make_redactor(FAKE_TOKEN, extra=mask_value(broken), mask="***")
    with caplog.at_level(logging.WARNING, logger="tg-logredact"):
        assert redact(f"early line with {FAKE_TOKEN}") == "early line with ***"
        assert redact("second line") == "second line"
    assert [r.getMessage() for r in caplog.records].count(
        "redact: extra scrubber raised NameError — falling back to base redaction "
        "(fix the extra callable)") == 1
