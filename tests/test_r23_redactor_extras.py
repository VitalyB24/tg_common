"""make_redactor takes several `extra` scrubbers - a list or a tuple - next to
the single callable it has always taken: they run in the order given, each
one guarded on its own (a scrubber that raises is skipped with one warning
and the ones after it still run), and an empty list is the base redaction."""
import io
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.log_redact import install_redaction, make_redactor, mask_value

FAKE_TOKEN = "123456789:" + "A" * 35
REDACT_LOG = "tg-logredact"


def _swap(old: str, new: str):
    return lambda text: text.replace(old, new)


def _boom(text: str) -> str:
    raise RuntimeError("synthetic scrubber failure")


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == REDACT_LOG and r.levelno == logging.WARNING]


@pytest.mark.parametrize("pack", [list, tuple], ids=["list", "tuple"])
def test_every_scrubber_of_a_sequence_runs_in_the_order_given(caplog, pack):
    with caplog.at_level(logging.DEBUG, logger=REDACT_LOG):
        redact = make_redactor(FAKE_TOKEN, extra=pack([_swap("alpha", "beta"), _swap("beta", "gamma")]))
        assert redact("alpha and beta") == "gamma and gamma"
        back = make_redactor(FAKE_TOKEN, extra=pack([_swap("beta", "gamma"), _swap("alpha", "beta")]))
        assert back("alpha and beta") == "beta and gamma"
    assert _warnings(caplog) == []


def test_a_scrubber_that_raises_does_not_stop_the_ones_after_it(caplog):
    redact = make_redactor(FAKE_TOKEN, extra=[_boom, _swap("hunter2", "***")])
    with caplog.at_level(logging.DEBUG, logger=REDACT_LOG):
        out = redact(f"pw=hunter2 token={FAKE_TOKEN}")
    assert out == "pw=*** token=<redacted>"
    assert len(_warnings(caplog)) == 1 and "RuntimeError" in _warnings(caplog)[0]


def test_a_scrubber_that_raises_keeps_what_the_ones_before_it_masked(caplog):
    redact = make_redactor(FAKE_TOKEN, extra=[_swap("hunter2", "***"), _boom, _swap("pw", "password")])
    with caplog.at_level(logging.DEBUG, logger=REDACT_LOG):
        assert redact("pw=hunter2") == "password=***"
    assert len(_warnings(caplog)) == 1


def test_each_raising_scrubber_is_warned_about_once(caplog):
    def other_boom(text: str) -> str:
        raise KeyError("synthetic")

    redact = make_redactor(FAKE_TOKEN, extra=[_boom, _swap("hunter2", "***"), other_boom])
    with caplog.at_level(logging.DEBUG, logger=REDACT_LOG):
        for _ in range(3):
            assert redact("pw=hunter2") == "pw=***"
    kinds = sorted(w.split("raised ")[1].split()[0] for w in _warnings(caplog))
    assert kinds == ["KeyError", "RuntimeError"]


@pytest.mark.parametrize("empty", [[], ()], ids=["list", "tuple"])
def test_an_empty_sequence_of_scrubbers_is_the_base_redaction(caplog, empty):
    line = f"GET https://api.telegram.org/bot{FAKE_TOKEN}/getMe pw=hunter2"
    with caplog.at_level(logging.DEBUG, logger=REDACT_LOG):
        assert make_redactor(FAKE_TOKEN, extra=empty)(line) == make_redactor(FAKE_TOKEN)(line)
    assert _warnings(caplog) == []


def test_a_secret_scrubber_and_a_value_mask_work_from_one_redactor(caplog):
    redact = make_redactor(FAKE_TOKEN, extra=[_swap("hunter2", "***"), mask_value(lambda: "s3cret-code")])
    with caplog.at_level(logging.DEBUG, logger=REDACT_LOG):
        out = redact(f"pw=hunter2 text='/auth s3cret-code' url=/bot{FAKE_TOKEN}/sendMessage")
    assert out == "pw=*** text='/auth ***' url=/bot<redacted>/sendMessage"
    assert _warnings(caplog) == []


def test_install_redaction_hands_a_list_of_scrubbers_through(caplog):
    stream = io.StringIO()
    lg = logging.getLogger("redactor-extras-install-test")
    handler = logging.StreamHandler(stream)
    lg.addHandler(handler)
    lg.propagate = False
    lg.setLevel(logging.INFO)
    try:
        with caplog.at_level(logging.DEBUG, logger=REDACT_LOG):
            redact = install_redaction(fmt="%(message)s", token=FAKE_TOKEN, logger=lg,
                                       extra=[_swap("hunter2", "***"), _swap("alice", "<user>")])
            lg.info("login alice pw=%s", "hunter2")
        assert stream.getvalue().strip() == "login <user> pw=***"
        assert redact("alice/hunter2") == "<user>/***"
        assert _warnings(caplog) == []
    finally:
        lg.removeHandler(handler)
        lg.propagate = True


# ---- what stays as it was -----------------------------------------------------------------

def test_a_single_scrubber_is_applied_after_the_base_masking_as_before():
    seen: list[str] = []

    def scrub(text: str) -> str:
        seen.append(text)
        return text.replace("hunter2", "***")

    redact = make_redactor(FAKE_TOKEN, extra=scrub)
    assert redact(f"pw=hunter2 token={FAKE_TOKEN}") == "pw=*** token=<redacted>"
    assert seen == ["pw=hunter2 token=<redacted>"]           # the scrubber never sees the token


def test_a_single_raising_scrubber_degrades_to_the_base_masking_with_one_warning(caplog):
    redact = make_redactor(FAKE_TOKEN, extra=_boom)
    with caplog.at_level(logging.DEBUG, logger=REDACT_LOG):
        assert redact(f"a {FAKE_TOKEN}") == "a <redacted>"
        assert redact(f"b {FAKE_TOKEN}") == "b <redacted>"
    assert _warnings(caplog) == [
        "redact: extra scrubber raised RuntimeError — falling back to base redaction (fix the extra callable)"]


def test_no_scrubber_at_all_is_the_base_redaction():
    assert make_redactor(FAKE_TOKEN)(f"x {FAKE_TOKEN} pw=hunter2") == "x <redacted> pw=hunter2"
    assert make_redactor(FAKE_TOKEN, None)(f"x {FAKE_TOKEN} pw=hunter2") == "x <redacted> pw=hunter2"
