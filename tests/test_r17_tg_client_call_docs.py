"""The ``TgClient.call`` docstring describes both of its modes: the default
raising one and ``raise_on_status=False``, in which every body comes back as a
dict and a non-JSON page degrades to an ``ok=false`` dict. These pin the
documentation, not the behaviour (test_tg_client_knobs.py covers that)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_client import TgClient


def _call_doc() -> str:
    return " ".join((TgClient.call.__doc__ or "").split())


def test_call_docstring_names_the_non_raising_mode():
    assert "raise_on_status" in _call_doc()


def test_call_docstring_names_the_non_json_degraded_body():
    assert "non-json response" in _call_doc()
