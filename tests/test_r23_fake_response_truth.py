"""FakeResponse answers a truth test and `.ok` the way a `requests` reply does:
true below 400, false from 400 up - so `if not r` and `if r.ok` take the same
branch on the double as on the real reply."""
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_client
from tg_common.testing import FakeResponse, FakeSession


def _real(status: int) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = b"{}"
    return r


@pytest.mark.parametrize("status", [200, 201, 204, 302, 399, 400, 401, 404, 409, 429, 500, 502])
def test_ok_and_the_truth_value_follow_the_status_as_a_requests_reply_does(status):
    real, fake = _real(status), FakeResponse(status)
    assert fake.ok is real.ok
    assert bool(fake) is bool(real)
    assert fake.ok is (status < 400)


def test_a_refused_reply_is_false_whatever_its_body_says():
    assert not FakeResponse(404, {"ok": True, "result": {"message_id": 1}})
    assert not FakeResponse(500, text="Internal Server Error")
    assert FakeResponse(200, {"ok": False, "description": "Bad Request"})      # the status decides, not the body


def test_the_error_of_raise_for_status_still_carries_the_false_reply():
    fake = FakeResponse(404, {"ok": False, "error_code": 404, "description": "Not Found"})
    assert not fake
    with pytest.raises(requests.HTTPError) as caught:
        fake.raise_for_status()
    assert caught.value.response is fake
    assert tg_client.error_description(caught.value) == "Not Found"


def test_a_false_reply_is_still_handed_out_by_the_session_queue():
    refused, fine = FakeResponse(503), FakeResponse()
    s = FakeSession(refused, fine)
    assert s.post("https://example.invalid/a") is refused and not refused
    assert s.get("https://example.invalid/b") is fine and fine
    assert s.queue == []
