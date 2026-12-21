"""FakeResponse(text_from_payload=True): `text` and `content` carry the payload
as JSON text, the way a real reply carries the body `json()` is parsed from.
Without the key they stay empty unless given, as they always were; a `text`
or a `content` given by the caller wins over the payload."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import FakeResponse

REFUSAL = {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}


def test_text_is_the_payload_as_json_when_asked_for():
    r = FakeResponse(400, REFUSAL, text_from_payload=True)
    assert json.loads(r.text) == REFUSAL
    assert r.json() == REFUSAL
    assert "chat not found" in r.text


def test_content_is_that_text_in_utf8():
    payload = {"ok": False, "description": "Ошибка: чат не найден ✅"}
    r = FakeResponse(400, payload, text_from_payload=True)
    assert r.content == r.text.encode("utf-8")
    assert json.loads(r.content.decode("utf-8")) == payload
    assert "чат не найден" in r.text                         # readable, not \u-escaped
    assert r.encoding == "utf-8"


def test_the_default_payload_is_spelled_out_as_well():
    r = FakeResponse(text_from_payload=True)
    assert json.loads(r.text) == {"ok": True, "result": {"message_id": 1}} == r.json()
    assert r.content == r.text.encode("utf-8")


def test_the_streamed_side_hands_the_derived_body_out():
    r = FakeResponse(200, {"ok": True, "result": list(range(40))}, text_from_payload=True)
    chunks = list(r.iter_content(16))
    assert len(chunks) > 1 and b"".join(chunks) == r.content
    assert json.loads(b"".join(chunks)) == r.json()


def test_a_text_given_by_the_caller_wins_over_the_payload():
    r = FakeResponse(502, REFUSAL, "<html>Bad Gateway</html>", text_from_payload=True)
    assert r.text == "<html>Bad Gateway</html>"
    assert r.content == b"<html>Bad Gateway</html>"
    assert r.json() == REFUSAL


def test_a_content_given_by_the_caller_wins_over_the_payload():
    r = FakeResponse(200, REFUSAL, content=b"\x89PNG\r\n", text_from_payload=True)
    assert r.content == b"\x89PNG\r\n"
    assert r.text == ""


@pytest.mark.parametrize("kwargs", [{"payload": ValueError("no body")}, {"json_error": True}],
                         ids=["payload_is_an_error_to_raise", "body_declared_not_json"])
def test_a_reply_whose_json_raises_gets_no_body_from_the_payload(kwargs):
    r = FakeResponse(200, text_from_payload=True, **kwargs)
    assert r.text == "" and r.content == b""
    with pytest.raises(ValueError):
        r.json()


# ---- what stays as it was -----------------------------------------------------------------

@pytest.mark.parametrize("payload", [None, REFUSAL], ids=["default_payload", "a_refusal"])
def test_without_the_key_text_and_content_stay_empty(payload):
    r = FakeResponse(400, payload)
    assert r.text == "" and r.content == b""
    assert list(r.iter_content(8)) == []


def test_without_the_key_a_given_text_is_kept_as_it_is():
    r = FakeResponse(400, REFUSAL, "Bad Request")
    assert r.text == "Bad Request" and r.content == b"Bad Request"


def test_the_key_cannot_be_passed_by_position():
    with pytest.raises(TypeError):
        FakeResponse(200, REFUSAL, "", True)
