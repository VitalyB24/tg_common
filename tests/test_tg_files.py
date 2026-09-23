"""Tests for tg_common.tg_files: multipart uploads, getFile downloads and the
429 retry_after parser."""
import json
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_files
from tg_common.tg_files import (download_bytes, file_url, reply_markup_form,
                                resolve_file_path, retry_after_secs, upload)

TOKEN = "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


class _Resp:
    def __init__(self, payload=None, status=200, text="", content=b""):
        self._payload = payload
        self.status_code = status
        self.text = text
        self.content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Session:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.posts = []
        self.gets = []

    def post(self, url, data=None, files=None, timeout=None):
        self.posts.append({"url": url, "data": data, "files": files, "timeout": timeout})
        r = self._responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def get(self, url, timeout=None):
        self.gets.append((url, timeout))
        r = self._responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def no_sleep(monkeypatch):
    calls = []
    monkeypatch.setattr(tg_files.time, "sleep", lambda s: calls.append(s))
    return calls


# ---- upload ---------------------------------------------------------------

def test_upload_posts_multipart_with_truncated_caption():
    s = _Session(_Resp({"ok": True, "result": {"message_id": 1}}))
    out = upload(s, TOKEN, "sendDocument", "document", ("f.txt", b"data", "text/plain"),
                 chat_id=100000001, caption="<b>" + "x" * 50, caption_limit=10,
                 truncate=lambda t, n: t[:n] + "…", http_timeout=7)
    assert out == {"ok": True, "result": {"message_id": 1}}
    p = s.posts[0]
    assert p["url"] == f"https://api.telegram.org/bot{TOKEN}/sendDocument"
    assert p["files"] == {"document": ("f.txt", b"data", "text/plain")}
    assert p["data"] == {"chat_id": "100000001", "caption": "<b>xxxxxxx…", "parse_mode": "HTML"}
    assert p["timeout"] == 7


def test_upload_without_caption_has_no_parse_mode_and_merges_extra_form():
    s = _Session(_Resp({"ok": True}))
    upload(s, TOKEN, "sendPhoto", "photo", ("p.png", b"\x89", "image/png"), chat_id=5,
           extra_form=reply_markup_form({"inline_keyboard": []}))
    assert s.posts[0]["data"] == {"chat_id": "5",
                                  "reply_markup": json.dumps({"inline_keyboard": []})}
    assert reply_markup_form(None) == {}


def test_upload_plain_slice_when_no_truncate():
    s = _Session(_Resp({"ok": True}))
    upload(s, TOKEN, "sendPhoto", "photo", ("p", b"", None), chat_id=1, caption="abcdef", caption_limit=3)
    assert s.posts[0]["data"]["caption"] == "abc"


def test_upload_non_json_body_degrades_to_not_ok():
    s = _Session(_Resp(ValueError("no json"), status=502, text="<html>"))
    out = upload(s, TOKEN, "sendDocument", "document", ("f", b"", None), chat_id=1)
    assert out == {"ok": False, "description": "non-json response (status 502)"}


def test_upload_returns_error_body_without_raise_for_status():
    s = _Session(_Resp({"ok": False, "description": "Bad Request"}, status=400))
    assert upload(s, TOKEN, "sendDocument", "document", ("f", b"", None), chat_id=1)["ok"] is False


def test_upload_raise_for_status_4xx_raises_immediately(no_sleep):
    s = _Session(_Resp({"ok": False}, status=400), _Resp({"ok": True}))
    with pytest.raises(requests.HTTPError):
        upload(s, TOKEN, "sendPhoto", "photo", ("p", b"", None), chat_id=1,
               raise_for_status=True, transient_retries=3)
    assert len(s.posts) == 1 and no_sleep == []


def test_upload_retries_transient_then_succeeds(no_sleep):
    s = _Session(requests.ConnectionError("reset"), _Resp({"ok": False}, status=503), _Resp({"ok": True}))
    out = upload(s, TOKEN, "sendPhoto", "photo", ("p", b"", None), chat_id=1,
                 raise_for_status=True, transient_retries=2, retry_backoff=0.5)
    assert out == {"ok": True}
    assert len(s.posts) == 3
    assert no_sleep == [0.5, 1.0]


def test_upload_reraises_after_retries_exhausted(no_sleep):
    s = _Session(requests.Timeout("t1"), requests.Timeout("t2"))
    with pytest.raises(requests.Timeout):
        upload(s, TOKEN, "sendPhoto", "photo", ("p", b"", None), chat_id=1, transient_retries=1)
    assert len(s.posts) == 2


def test_upload_network_error_propagates_without_retries():
    s = _Session(requests.ConnectionError("down"))
    with pytest.raises(requests.ConnectionError):
        upload(s, TOKEN, "sendDocument", "document", ("f", b"", None), chat_id=1)


# ---- download -------------------------------------------------------------

def test_resolve_file_path_and_url():
    assert resolve_file_path(lambda m, **kw: {"ok": True, "result": {"file_path": "docs/a.pdf"}}, "fid") == "docs/a.pdf"
    assert resolve_file_path(lambda m, **kw: {"ok": True, "result": {}}, "fid") is None
    assert resolve_file_path(lambda m, **kw: {"ok": False}, "fid") is None
    assert file_url(TOKEN, "docs/a.pdf") == f"https://api.telegram.org/file/bot{TOKEN}/docs/a.pdf"


def test_download_bytes_fetches_content_via_file_url():
    s = _Session(_Resp(content=b"PK\x03\x04"))
    calls = []

    def tg(method, **kw):
        calls.append((method, kw))
        return {"ok": True, "result": {"file_path": "documents/x.xlsx"}}

    assert download_bytes(s, TOKEN, "fid", tg_call=tg, http_timeout=9) == b"PK\x03\x04"
    assert calls == [("getFile", {"file_id": "fid"})]
    assert s.gets == [(file_url(TOKEN, "documents/x.xlsx"), 9)]


def test_download_bytes_none_without_path_and_no_get():
    s = _Session()
    assert download_bytes(s, TOKEN, "fid", tg_call=lambda m, **kw: {"ok": True, "result": {}}) is None
    assert s.gets == []


def test_download_bytes_http_error_propagates():
    s = _Session(_Resp(status=404))
    with pytest.raises(requests.HTTPError):
        download_bytes(s, TOKEN, "fid", tg_call=lambda m, **kw: {"ok": True, "result": {"file_path": "p"}})


# ---- retry_after ----------------------------------------------------------

def test_retry_after_secs_dict_string_and_clamps():
    assert retry_after_secs({"parameters": {"retry_after": 7}}) == 7.0
    assert retry_after_secs('{"parameters": {"retry_after": 120}}', cap=60) == 60.0
    assert retry_after_secs({"parameters": {"retry_after": 0}}, default=1.0) == 0.0
    assert retry_after_secs({"parameters": {"retry_after": -5}}) == 0.0


def test_retry_after_secs_default_when_absent_or_malformed():
    assert retry_after_secs({"ok": False}) == 1.0
    assert retry_after_secs("not json", default=2.0) == 2.0
    assert retry_after_secs({"parameters": {"retry_after": "soon"}}) == 1.0
