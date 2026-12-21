"""What a FakeSession does with a queued exception: an instance or a class, of
any exception - KeyboardInterrupt and SystemExit too - is raised by the call
it answers, never handed back as the reply."""
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import FakeResponse, FakeSession


def test_a_queued_exception_class_is_raised_not_handed_back():
    s = FakeSession(requests.ConnectionError, FakeResponse())
    with pytest.raises(requests.ConnectionError):
        s.post("https://example.invalid/send")
    assert s.post("https://example.invalid/send").status_code == 200       # the queue goes on in order
    assert s.queue == [] and len(s.posts) == 2


@pytest.mark.parametrize("queued, raised", [
    (KeyboardInterrupt("stop"), KeyboardInterrupt),
    (SystemExit(3), SystemExit),
    (KeyboardInterrupt, KeyboardInterrupt),
], ids=["interrupt_instance", "exit_instance", "interrupt_class"])
def test_a_queued_exception_outside_exception_is_raised_too(queued, raised):
    s = FakeSession(queued)
    with pytest.raises(raised):
        s.get("https://example.invalid/file")
    assert s.queue == [] and len(s.gets) == 1


def test_a_class_that_is_no_exception_is_still_a_reply():
    s = FakeSession(dict, FakeResponse)
    assert s.post("https://example.invalid/send") is dict
    assert s.post("https://example.invalid/send") is FakeResponse
